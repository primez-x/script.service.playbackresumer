import random

from bossanova808.logger import Logger
from bossanova808.notify import Notify
from bossanova808.playback import Playback
from bossanova808.utilities import send_kodi_json

# noinspection PyPackages
from .store import Store
import json
import time
import os
import xbmc

# Wait this long after the last seek before saving, so a burst of seeks is saved once
SEEK_DEBOUNCE_SECONDS = 1.5
# After a normal end, wait up to this long for a next item to start before clearing the resume point
END_SETTLE_SECONDS = 3.0
END_POLL_SECONDS = 0.1
# Longest main loop wait - also the most a callback's newly scheduled work can be delayed by
IDLE_WAIT_SECONDS = 1.0
PVR_READY_TIMEOUT_SECONDS = 20
# JSON-RPC error code Kodi returns when Kodi rejects a Set*Details call outright
JSONRPC_INVALID_PARAMS = -32602
# Non-library streams with these schemes are transient - storing a resume point for them only bloats MyVideos*.db
TRANSIENT_SCHEMES = ('rtsp://', 'rtmp://', 'udp://', 'rtp://', 'mms://', 'plugin://')


class KodiPlayer(xbmc.Player):
    """
    This class represents/monitors the Kodi video player.

    The callbacks only record state transitions; playback_resumer.run() calls run_scheduled_work()
    to do the actual saving, so no callback ever blocks (or nests other callbacks inside the callback).
    """

    def onAVStarted(self):
        Logger.info("onAVStarted")
        Store.playback_generation += 1
        # Whatever was tracked before has finished
        Store.reset_session()

        if not self.isPlayingVideo():
            Logger.info(f"Not playing a video - skipping: {self._playing_file()}")
            return

        file = self._playing_file()
        if not file:
            Logger.info("Playback stopped before the playback could be tracked - skipping")
            return
        if Store.is_excluded(file):
            Logger.info("Skipping excluded filepath: " + file)
            return

        # A new video is tracked - the previous video's startup-resume record is now obsolete
        if Store.resume_on_startup:
            Store.clear_old_play_details()

        playback = Playback()
        try:
            playback.update_playback_details(file, self.getPlayingItem())
        except RuntimeError:
            Logger.info("Playback stopped before the playback could be tracked - skipping")
            return
        Store.current_playback = playback
        Logger.info(f'Kodi type: {playback.type}, source: {playback.source}, dbid: {playback.dbid}')
        # First save (or live TV's only save) on the next main loop tick
        Store.next_save_at = time.monotonic()

    def onPlayBackPaused(self):
        Logger.info('onPlayBackPaused')
        Store.playback_generation += 1
        Store.is_paused = True
        # Flush the paused position once - no further saves until playback resumes
        if Store.current_playback:
            Store.next_save_at = time.monotonic()

    def onPlayBackResumed(self):
        Logger.info('onPlayBackResumed')
        Store.playback_generation += 1
        Store.is_paused = False
        if Store.current_playback:
            Store.next_save_at = time.monotonic() + Store.save_interval_seconds

    def onPlayBackEnded(self):  # video ended normally (user didn't stop it)
        Logger.info("onPlayBackEnded")
        Store.playback_generation += 1
        # The main loop clears the resume point and autoplays (see _finish_ended_playback)
        Store.pending_end = (Store.current_playback, Store.db_sync_disabled, time.monotonic() + END_SETTLE_SECONDS)
        Store.reset_session()

    def onPlayBackStopped(self):
        """
        Stopped normally - Kodi persists the native resume point itself, so just forget the playback.
        The stored playback (for resume on startup) is kept, as Kodi may be shutting down.
        """
        Logger.info("onPlayBackStopped")
        Store.playback_generation += 1
        Store.reset_session()

    def onPlayBackError(self):
        Logger.info("onPlayBackError")
        Store.playback_generation += 1
        Store.reset_session()

    def onPlayBackSeek(self, time_to_seek, seek_offset):
        """
        Handle a user-initiated seek: save the new position once the seek burst settles.

        Parameters:
            time_to_seek (float): The target time position of the seek (milliseconds).
            seek_offset (float): The relative offset of the seek from the previous position (milliseconds).
        """
        Logger.info(f'onPlayBackSeek time {time_to_seek}, seekOffset {seek_offset}')
        self._schedule_seek_save()

    def onPlayBackSeekChapter(self, chapter):
        Logger.info(f'onPlayBackSeekChapter chapter: {chapter}')
        self._schedule_seek_save()

    def onPlayBackSpeedChanged(self, speed):
        # Fast forward/rewind moves the position without a seek event - re-check the position like a seek
        Logger.info(f'onPlayBackSpeedChanged speed: {speed}')
        self._schedule_seek_save()

    @staticmethod
    def _schedule_seek_save():
        Store.playback_generation += 1
        if Store.current_playback:
            Store.seek_deadline = time.monotonic() + SEEK_DEBOUNCE_SECONDS

    def _playing_file(self):
        try:
            return self.getPlayingFile()
        except RuntimeError:
            return ''

    def run_scheduled_work(self):
        """
        Do whatever saving/clearing is due. Called from the service's main loop.

        :return: how long (seconds) the main loop may wait before calling this again
        """
        now = time.monotonic()

        if Store.pending_end and not self._finish_ended_playback(now):
            return END_POLL_SECONDS

        if Store.seek_deadline is not None and now >= Store.seek_deadline:
            Store.seek_deadline = None
            self._save_position(after_seek=True)

        if Store.next_save_at is not None and now >= Store.next_save_at:
            Store.next_save_at = None
            try:
                self._save_position(after_seek=False)
            except Exception:
                # A failed save must not end the periodic saves
                if Store.next_save_at is None and not Store.is_paused:
                    Store.next_save_at = now + Store.save_interval_seconds
                raise

        timeout = IDLE_WAIT_SECONDS
        for deadline in (Store.seek_deadline, Store.next_save_at):
            if deadline is not None:
                timeout = min(timeout, deadline - now)
        return max(timeout, END_POLL_SECONDS)

    def _finish_ended_playback(self, now):
        """
        Clear the resume point of a playback that ended normally, then autoplay a random video if enabled.
        Waits (up to END_SETTLE_SECONDS) for a next item to start or for Kodi to shut down first.

        :return: True when the pending end is finished, False to poll again shortly
        """
        playback, db_sync_disabled, deadline = Store.pending_end
        if Store.kodi_event_monitor.abortRequested():
            Logger.info("Kodi is shutting down, so Kodi will save resume point")
            Store.pending_end = None
            return True
        if now < deadline and not self.isPlaying():
            return False

        Store.pending_end = None
        # Only rewrite the stored playback if no newer video session has taken the stored playback over
        self.update_resume_point(0, playback,
                                 write_tracker=Store.current_playback is None,
                                 sync_db=not db_sync_disabled)
        self.autoplay_random_if_enabled()
        return True

    def _save_position(self, after_seek):
        """
        Save the current playback position, skipping anything that would not change the stored data,
        and schedule the next periodic save.

        :param after_seek: True when saving after a (debounced) seek or speed change
        """
        playback = Store.current_playback
        if not playback:
            return
        generation = Store.playback_generation
        now = time.monotonic()
        live = playback.source == "pvr_live"

        if not self.isPlaying():
            return
        try:
            seconds = int(self.getTime())
        except RuntimeError:
            if after_seek:
                Logger.warning("Could not get playing time - seeked past end?  Clearing resume point.")
                self.update_resume_point(0, playback, sync_db=not Store.db_sync_disabled)
            else:
                Logger.debug('Could not get current playback time from player')
                if not Store.is_paused and not live:
                    Store.next_save_at = now + Store.save_interval_seconds
            return

        # A callback changed the playback state meanwhile - that callback has (re)scheduled whatever is needed
        if generation != Store.playback_generation or playback is not Store.current_playback:
            return

        # Live TV has no meaningful position - store the channel once, when the channel starts
        if live:
            if Store.resume_on_startup and Store.last_saved_seconds is None:
                self.update_resume_point(seconds, playback)
            return

        # Nothing would be stored at all (until a setting change calls Store.request_save_now())
        if not Store.resume_on_startup and (Store.db_sync_disabled or not self._can_sync_db(playback)):
            return

        total = playback.totaltime
        past_end = bool(total) and int((seconds * 100) / total) > (100 - Store.ignore_percent_at_end)
        before_start = seconds < Store.ignore_seconds_at_start

        if seconds != Store.last_saved_seconds and (after_seek or not before_start):
            self.update_resume_point(seconds, playback, sync_db=not Store.db_sync_disabled)

        if Store.is_paused or past_end:
            # Paused: the position will not change until resumed/seeked.
            # Past ignorepercentatend: nothing is saved until a seek back.
            return
        if before_start:
            Store.next_save_at = now + (Store.ignore_seconds_at_start - seconds)
        else:
            Store.next_save_at = now + Store.save_interval_seconds

    @staticmethod
    def _can_sync_db(playback):
        """
        Whether a resume point for this playback can be stored in the Kodi video database
        """
        # Neither PVR source accepts a library/file resume point via JSON-RPC - Files.SetFileDetails
        # rejects pvr:// paths outright ("Invalid params"), and there's no VideoLibrary.SetXDetails
        # equivalent for PVR recordings. Our own tracker file is what resume_if_was_playing()
        # actually uses for them.
        if playback.source in ("pvr_live", "pvr_recording"):
            return False
        # Non-library streams are transient - a Files.SetFileDetails row for them is never used again
        if not playback.dbid and (playback.file or '').lower().startswith(TRANSIENT_SCHEMES):
            return False
        return True

    def update_resume_point(self, seconds, playback, write_tracker=True, sync_db=True):
        """
        This is where the work is done - stores a new resume point for a playback, in our own tracker
        file (for resume on startup) and in the Kodi library

        :param seconds: target resume time in seconds, 0 to clear the resume point
        :param playback: the Playback to store the resume point for
        :param write_tracker: False to leave the stored playback (playback.json) alone
        :param sync_db: False to skip the Kodi video database
        :return: None
        """

        # cast to int just to be sure
        seconds = int(seconds)

        # short circuit if we haven't got a record of the file that is currently playing
        if not playback or not playback.file:
            Logger.debug("No current playback recorded - therefore not setting resume point")
            return

        # Short circuit if current time < Kodi's ignoresecondsatstart setting - doesn't apply to
        # live TV, which has no meaningful position to wait out; we want to remember the channel
        # that was on immediately, not after some seconds of viewing
        if playback.source != "pvr_live" and 0 < seconds < Store.ignore_seconds_at_start:
            Logger.debug(f'Not updating resume point as current time ({seconds}) is below Kodi\'s ignoresecondsatstart'
                         f' setting of {Store.ignore_seconds_at_start}')
            return

        # if current time > Kodi's ignorepercentatend setting
        total = playback.totaltime
        if total and playback.source != "pvr_live":
            percent_played = int((seconds * 100) / total)
            if percent_played > (100 - Store.ignore_percent_at_end):
                Logger.debug(f"Not updating resume point as current percent played ({percent_played}) is above Kodi's ignorepercentatend setting of {Store.ignore_percent_at_end}")
                return

        # OK, BELOW HERE, we're probably going to set a resume point
        playback.resumetime = seconds
        if playback is Store.current_playback:
            Store.last_saved_seconds = seconds

        # First update our own tracker file (used to resume on next startup) with the full
        # playback details, not just the resume point - so we can rebuild a proper ListItem
        # (title, art, episode/season etc) for Kodi to display when resuming after a restart.
        if write_tracker and Store.resume_on_startup:
            Logger.debug(f'Setting custom resume seconds to {seconds}')
            Store.save_playback(playback)

        if not sync_db or not self._can_sync_db(playback):
            return

        # Log what we are doing
        if seconds == 0:
            Logger.debug(f'Removing resume point for: {playback.file}, type: {playback.type}, dbid: {playback.dbid}')
        else:
            Logger.debug(f'Setting resume point for: {playback.file}, type: {playback.type}, dbid: {playback.dbid}, to: {seconds} seconds')

        # Determine the JSON-RPC setFooDetails method to use and what the library id name is based of the type of video
        id_name = None
        if playback.dbid and playback.type == 'episode':
            method = 'VideoLibrary.SetEpisodeDetails'
            id_name = 'episodeid'
        elif playback.dbid and playback.type == 'movie':
            method = 'VideoLibrary.SetMovieDetails'
            id_name = 'movieid'
        elif playback.dbid and playback.type == 'musicvideo':
            method = 'VideoLibrary.SetMusicVideoDetails'
            id_name = 'musicvideoid'
        else:
            Logger.debug(f'Not a recognised library item (type [{playback.type}], dbid [{playback.dbid}]) - treating as a non-library video')
            method = 'Files.SetFileDetails'

        json_dict = {
            "jsonrpc": "2.0",
            "id": "setResumePoint",
            "method": method,
        }
        if id_name:
            params = {
                    id_name: playback.dbid,
                    "resume": {
                        "position": seconds,
                        "total": total
                    }
            }
        else:
            params = {
                "file": playback.file,
                "media": "video",
                "resume": {
                    "position": seconds,
                    "total": total
                }
            }

        json_dict['params'] = params
        query = json.dumps(json_dict)
        response = send_kodi_json(f'Set resume point for: {playback.file}, type: {playback.type}, dbid: {playback.dbid}, to: {seconds} seconds, total: {total}', query)

        # Kodi rejects this item outright - don't retry the same doomed call every interval
        error = response.get('error') if isinstance(response, dict) else None
        if isinstance(error, dict) and error.get('code') == JSONRPC_INVALID_PARAMS and playback is Store.current_playback:
            Logger.warning(f'Kodi rejected the resume point for {playback.file} - not storing the resume point in the Kodi library for this playback')
            Store.db_sync_disabled = True

    def resume_if_was_playing(self):
        """
        Attempt to resume playback after a previous shutdown if resuming is enabled and saved resume data exist.

        If configured and valid resume data are present, rebuilds a proper ListItem (title, artwork,
        episode/season etc) from the persisted playback details and starts it with a StartOffset
        property set to the saved resume point - Kodi applies this directly when opening the file, so
        there's no separate seek call needed (and so nothing to race against the periodic saves). PVR is a special case throughout - both live TV and recordings are started via the
        PlayMedia(...) builtin rather than Player.play(), since a directly-resolved ListItem never
        routes through Kodi's PVR-aware CPVRGUIActionsPlayback playback path, so Kodi never activates
        a real PVR session (no channel-up/down, no OSD, etc) even though basic playback "works" -
        confirmed still required on current Kodi, not just an old-Kodi workaround (see
        https://forum.kodi.tv/showthread.php?tid=381623, posts #17-18). Specifically:
        - Live TV has no seek position at all - "resuming" just means retuning the channel, via
          PlayMedia(path) with no resume keyword.
        - PVR recordings do have a real position, but a manually-set StartOffset causes a black screen
          rather than actually resuming them. Kodi's own PVR manager already tracks each recording's
          resume position itself - the PVR client addon persists it to the backend automatically as
          part of ordinary playback, regardless of what started that playback - which is why the
          native "Resume from..." prompt just works. The reliable way to use that tracked position from
          an addon is PlayMedia(path, resume) - the same builtin Kodi's own resume prompt uses under
          the hood - rather than setting a position of our own.
        The whole attempt is wrapped so a player exception can never crash the service.

        Returns:
            True if a resume was attempted (playback was started), False otherwise.
        """

        Logger.info("resume_if_was_playing: checking whether to attempt a resume on startup")

        if not Store.resume_on_startup:
            Logger.info("resume_if_was_playing: 'resume on startup' setting is disabled - not attempting resume")
            # Never let a record left over from when the setting was enabled be resumed later
            Store.clear_old_play_details()
            return False

        if not os.path.exists(Store.file_to_store_playback):
            Logger.info(f"resume_if_was_playing: no stored playback found ({Store.file_to_store_playback}) - not attempting resume")
            return False

        try:
            with open(Store.file_to_store_playback, 'r', encoding='utf-8') as f:
                playback = Playback.from_dict(json.load(f))
        except (OSError, ValueError, TypeError) as e:
            Logger.error(f"resume_if_was_playing: error reading/parsing stored playback, therefore not resuming: {e}")
            return False

        if not playback.file:
            Logger.info("resume_if_was_playing: stored playback has no file path - not attempting resume")
            return False

        # Live TV has no seek position to resume to at all - "resuming" just means retuning the
        # channel, so it's not gated on resumetime the way a video's position is. PVR recordings do
        # have a real resume position and are still gated on resumetime (to decide whether this is
        # worth resuming at all), but the actual position used comes from Kodi/NextPVR's own tracking
        # (via PlayMedia resume, see docstring) rather than our own - our locally-observed resumetime
        # is only used here as a "was this being watched" signal.
        is_live = playback.source == "pvr_live"
        is_recording = playback.source == "pvr_recording"
        is_pvr = is_live or is_recording
        str_timestamp = None
        if is_live:
            Logger.info(f"resume_if_was_playing: will attempt to resume live channel [{playback.pluginlabel}]")
        else:
            if not playback.resumetime or playback.resumetime < Store.ignore_seconds_at_start:
                Logger.info(f"resume_if_was_playing: stored resume point is {playback.resumetime} - nothing meaningful to resume, not resuming")
                return False
            str_timestamp = playback.resume_timestamp
            if is_recording:
                Logger.info(f"resume_if_was_playing: will attempt to resume [{playback.pluginlabel}] (last seen around {str_timestamp}) "
                            f"via Kodi's own PVR resume tracking")
            else:
                Logger.info(f"resume_if_was_playing: will attempt to resume [{playback.pluginlabel}] at {str_timestamp} ({playback.resumetime} seconds)")

        try:
            # PVR items (live or recorded) are started via PlayMedia, not Player.play() - see
            # docstring above - so no ListItem is built/used for them at all; Kodi resolves its own
            # item (with its own metadata) for both. A manually-set StartOffset works fine for
            # ordinary library/file playback, so that's still built and used as before.
            list_item = None if is_pvr else playback.create_list_item_from_playback()
            if list_item is not None:
                list_item.setProperty('StartOffset', str(playback.resumetime))

            # PVR items (live or recorded) can fail to resolve for several seconds after Kodi
            # startup, while the PVR manager is still connecting to the backend and loading
            # channels/recordings - wait for the channels to load first, then still retry a few
            # times rather than giving up on the first attempt. Library/file playback doesn't have
            # this startup race, so one 10s-wait attempt, as before, is enough for those.
            if is_pvr and not self._wait_for_pvr():
                Logger.info("resume_if_was_playing: abort requested while waiting for PVR - giving up on resume")
                return False
            max_attempts = 15 if is_pvr else 1
            wait_iterations = 30 if is_pvr else 100  # 3s per attempt (PVR) vs one 10s wait (VOD)
            started = False
            for attempt in range(1, max_attempts + 1):
                if is_recording:
                    xbmc.executebuiltin(f'PlayMedia("{playback.file}", resume)')
                elif is_live:
                    xbmc.executebuiltin(f'PlayMedia("{playback.file}")')
                else:
                    self.play(playback.file, list_item)

                for i in range(wait_iterations):
                    if self.isPlayingVideo():
                        started = True
                        break
                    if Store.kodi_event_monitor.waitForAbort(0.1):
                        Logger.info("resume_if_was_playing: abort requested while waiting for playback to start - giving up on resume")
                        return False

                if started:
                    break

                if attempt < max_attempts:
                    Logger.info(f"resume_if_was_playing: playback did not start on attempt {attempt}/{max_attempts} "
                                f"(PVR backend may still be starting up) - retrying shortly")
                    if Store.kodi_event_monitor.waitForAbort(2):
                        Logger.info("resume_if_was_playing: abort requested while waiting to retry - giving up on resume")
                        return False

            if not started:
                Logger.warning(f"resume_if_was_playing: giving up after {max_attempts} attempt(s) - playback never started")
                return False

            image = playback.poster or playback.icon
            if is_live:
                # Retuning live TV involves Kodi spinning up a full PVR session (buffering etc),
                # which can take several seconds - call this out so it doesn't read as broken
                Notify.kodi_notification(f'Re-tuning live TV: {playback.pluginlabel_short} (this may take a moment)', 5000, image)
            elif is_recording:
                Notify.kodi_notification(f'Resuming PVR Recording: {playback.pluginlabel_short} at {str_timestamp}', 5000, image)
            else:
                Notify.kodi_notification(f'Resuming: {playback.pluginlabel_short} at {str_timestamp}', 5000, image)
            return True

        except Exception as e:
            # Belt and braces: nothing in the resume path should ever be allowed to raise up out
            # of this function and crash the service - that leaves the whole addon not running for
            # the rest of the session, which is far worse than a failed resume.
            Logger.error(f"resume_if_was_playing: unexpected exception during resume attempt - giving up on resume, but continuing normally: {e}")
            return False

    @staticmethod
    def _wait_for_pvr():
        """
        Wait (up to PVR_READY_TIMEOUT_SECONDS) for the PVR manager to load the PVR channels.

        :return: False if Kodi is shutting down, otherwise True (also on timeout - playback is retried anyway)
        """
        deadline = time.monotonic() + PVR_READY_TIMEOUT_SECONDS
        while not xbmc.getCondVisibility('PVR.HasTVChannels | PVR.HasRadioChannels'):
            if time.monotonic() >= deadline:
                Logger.info("resume_if_was_playing: PVR channels still not loaded - trying to resume anyway")
                return True
            if Store.kodi_event_monitor.waitForAbort(0.25):
                return False
        return True

    def get_random_library_video(self):
        """
        Selects a random video file path from the Kodi library.
        
        Chooses among episodes, movies, and music videos and returns the file path of a randomly selected item if one exists. Updates Store.video_types_in_library to reflect whether a given type is present. If the library contains no eligible videos, no selection is made.
        
        Returns:
            str: File path of the selected video.
            False: If no episodes, movies, or music videos exist in the library.
        """

        methods = {'episodes': 'GetEpisodes', 'movies': 'GetMovies', 'musicvideos': 'GetMusicVideos'}

        while True:
            available_types = [video_type for video_type, present in Store.video_types_in_library.items() if present]
            # Short circuit if library is empty
            if not available_types:
                Logger.warning('No episodes, movies, or music videos exist in the Kodi library. Cannot autoplay a random video.')
                return False

            result_type = random.choice(available_types)
            Logger.info(f'Getting a random video from: {result_type}')

            query = {
                    "jsonrpc": "2.0",
                    "id": "randomLibraryVideo",
                    "method": "VideoLibrary." + methods[result_type],
                    "params": {
                        "limits": {
                            "end": 1
                        },
                        "sort": {
                            "method": "random"
                        },
                        "properties": [
                            "file"
                        ]
                    }
            }

            json_response = send_kodi_json(f'Get a random video from: {result_type}', query)
            result = json_response.get('result') if json_response else None

            # found a video!
            if result and result.get('limits', {}).get('total', 0) > 0:
                return result[result_type][0]['file']

            # no videos of this type - try one of the remaining types
            Logger.info("There are no " + result_type + " in the library")
            Store.video_types_in_library[result_type] = False

    def autoplay_random_if_enabled(self):
        """
        Play a random video, if the setting is enabled
        :return:
        """

        if Store.autoplay_random:

            Logger.info("Autoplay random is enabled in addon settings, so will play a new random video now.")

            video_playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)

            # make sure the current playlist has finished completely
            if not self.isPlayingVideo() \
                    and (video_playlist.getposition() == -1 or video_playlist.getposition() == video_playlist.size()):
                full_path = self.get_random_library_video()
                if not full_path:
                    Logger.info("No random video available to autoplay.")
                    return
                Logger.info(f"Auto-playing next random video because nothing is playing and playlist is empty: {full_path}")
                self.play(full_path)
                Notify.info(f'Auto-playing random video: {full_path}')
            else:
                Logger.info(f'Not auto-playing random as playlist not empty or something is playing.')
                Logger.info(f'Current playlist position: {video_playlist.getposition()}, playlist size: {video_playlist.size()}')
