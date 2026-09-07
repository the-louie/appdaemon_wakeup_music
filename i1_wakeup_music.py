import appdaemon.plugins.hass.hassapi as hass
import traceback
import json
import time

import ha_states
from datetime import datetime, timedelta
from typing import Dict, Optional


class WakeupMusic(hass.Hass):
    """
    AppDaemon app for managing wakeup music functionality.

    This app triggers music playback on specified media players at scheduled wakeup times.
    Supports volume ramping and multiple media players. Supports Spotify, YouTube Music, URLs, and local
    library music sources. Supports Music Assistant integration for authenticated
    music service playback.
    """

    WEEKDAYS = frozenset({"monday", "tuesday", "wednesday", "thursday",
                          "friday", "saturday", "sunday"})

    def _num(self, key, default, cast):
        """Guarded cast (T-24/F7): a YAML typo raises a ValueError that names
        the key, instead of detonating inside a blanket except into a
        loaded-but-inert app."""
        raw = self.args.get(key, default)
        try:
            return cast(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key!r} must be a number, got {raw!r} "
                             f"({type(raw).__name__})") from None

    def initialize(self):
        """Initialize the WakeupMusic app and set up scheduling.

        T-24 (S10-01): config errors RAISE (policy D1). The old code had nine
        checks that each logged ERROR and returned -- AppDaemon then marked
        the app started and the admin console showed idle: a healthy-looking
        corpse, exactly the failure D1 exists to prevent. A raise is a failed
        app, which the watchdog reports to a phone.
        """
        # State tracking FIRST (T-24/F6): these existed only after every
        # validation return, so a bailed app raised AttributeError inside its
        # own terminate(). Now no exit path leaves them unset.
        self.is_playing = False
        self.current_volume_handle = None
        self.stop_playback_handle = None
        self.fadeout_volume_handle = None
        self.error_state = False
        self.active_media_players = []
        self.ma_player_cache = {}
        self.original_volumes = {}
        self.calendar_exception_cached = False
        self.active_timer = None

        self.log("Initializing WakeupMusic app", level="INFO")

        self.days = self.args.get("days")
        self.media_players = self._get_config_list("media_players", [])
        if not isinstance(self.days, dict) or not self.days:
            raise ValueError(f"'days' must be a non-empty dict of weekday "
                             f"configs, got {self.days!r}")
        if not self.media_players:
            raise ValueError("'media_players' must be a non-empty list")

        # Schedule shape (T-24/F8): parsed and checked here, so nothing
        # parses config at 06:40 on a school morning. This app's parser is
        # a two-part split -- "06:20:00" does NOT work, and an unquoted
        # 6:40 in YAML is the integer 400 (1.1 sexagesimal).
        for day, cfg in self.days.items():
            if day not in self.WEEKDAYS:
                raise ValueError(f"day key {day!r} is not a lowercase "
                                 f"weekday name")
            if not isinstance(cfg, dict):
                raise ValueError(f"{day}: config must be a dict, got {cfg!r}")
            if not cfg.get("active", False):
                continue
            missing = [k for k in ("start", "turnoff") if k not in cfg]
            if missing:
                raise ValueError(f"{day}: active day is missing {missing}")
            parsed = {}
            for key in ("start", "turnoff"):
                v = cfg[key]
                if not isinstance(v, str):
                    raise ValueError(
                        f"{day}: {key} must be a quoted \"H:MM\" string, got "
                        f"{v!r} ({type(v).__name__}) -- an unquoted 6:40 in "
                        f"YAML is the integer 400")
                parts = v.split(":")
                if len(parts) != 2 or not all(x.isdigit() for x in parts):
                    raise ValueError(
                        f"{day}: {key} must be H:MM or HH:MM (this app does "
                        f"not accept seconds), got {v!r}")
                h, m = int(parts[0]), int(parts[1])
                if not (0 <= h < 24 and 0 <= m < 60):
                    raise ValueError(f"{day}: {key} {v!r} is out of range")
                parsed[key] = h * 60 + m
            if parsed["turnoff"] == parsed["start"]:
                raise ValueError(
                    f"{day}: turnoff equals start ({cfg['start']}) -- a "
                    f"zero-length (or ambiguous 24h) window")
            # turnoff < start is a CROSS-MIDNIGHT window (T-27/A10): the
            # schedule builder wraps turnoff to the next day, and the
            # wrapped window is by construction under 24h.

        self.music_source = self.args.get("music_source", "")
        self.initial_volume = self._num("initial_volume", 0.1, float)
        self.target_volume = self._num("target_volume", 0.5, float)
        self.ramp_duration = self._num("ramp_duration", 300, int)
        self.ramp_steps = self._num("ramp_steps", 10, int)
        self.play_duration = self._num("play_duration", 1500, int)
        self.cal_name = self.args.get("calendar")
        self.cal_entity = (
            None if not self.cal_name
            else self.cal_name if str(self.cal_name).startswith("calendar.")
            else f"calendar.{self.cal_name}"
        )
        self._ambiguity_notified_on = None
        # T-23: fatal missing-entity checks are gated OFF by default because
        # Music Assistant is deliberately down while other problems are
        # debugged (measured 2026-09-07: both mass_voice entities 404, the
        # music_assistant domain unregistered). Flip strict_entities: true
        # once MA is back, and a typo in media_players becomes a failed app
        # at load (D1) instead of a silent morning.
        self.strict_entities = bool(self.args.get("strict_entities", False))
        # Notification plumbing (T-23): a wakeup alarm that did not fire is
        # exactly the case nobody reads a log for. Same target + channel as
        # the watchdog and wakeup_light (T-52: a new Android channel would
        # be silently discarded until created on the phone).
        self.notify_targets = self.args.get(
            "notify_targets", ["mobile_app_pixel_9_pro"])
        self.notification_channel = self.args.get(
            "notification_channel", "watchdog_alerts")
        self.notification_priority = self.args.get(
            "notification_priority", "high")


        # Music Assistant configuration parameters
        self.use_music_assistant = self.args.get("use_music_assistant", None)
        self.music_assistant_config_entry_id = self.args.get("music_assistant_config_entry_id", None)
        self.enqueue = self.args.get("enqueue", "replace")
        self.radio_mode = bool(self.args.get("radio_mode", False))
        self.media_type = self.args.get("media_type", None)

        # Validate Music Assistant configuration (T-24: an invalid
        # value used to be silently coerced to "replace")
        if self.enqueue not in ["play", "replace", "next", "replace_next", "add"]:
            raise ValueError(f"'enqueue' must be one of play/replace/"
                             f"next/replace_next/add, got {self.enqueue!r}")

        if not self.music_source:
            raise ValueError("'music_source' must be non-empty")

        # Detect and log music source type
        if self._is_youtube_music_url(self.music_source):
            self.log("YouTube Music source detected", level="INFO")
            # Check authentication status for YouTube Music media players
            for media_player in self.media_players:
                self._check_youtube_music_authentication(media_player)
        elif self.music_source.startswith("spotify:") or self.music_source.startswith("spotify://") or "open.spotify.com" in self.music_source:
            self.log("Spotify source detected", level="INFO")
        elif self.music_source.startswith("http://") or self.music_source.startswith("https://"):
            self.log("URL-based source detected", level="INFO")
        elif self.music_source.startswith("library://"):
            self.log("Local library source detected", level="INFO")

        # Volume / ramp / duration ranges (T-24: raises, not returns)
        if not (0.0 <= self.initial_volume <= 1.0):
            raise ValueError(f"'initial_volume' must be in 0.0..1.0, "
                             f"got {self.initial_volume}")
        if not (0.0 <= self.target_volume <= 1.0):
            raise ValueError(f"'target_volume' must be in 0.0..1.0, "
                             f"got {self.target_volume}")
        if self.initial_volume > self.target_volume:
            raise ValueError(f"initial_volume ({self.initial_volume}) "
                             f"must be <= target_volume "
                             f"({self.target_volume})")
        if self.ramp_duration <= 0:
            raise ValueError(f"'ramp_duration' must be > 0, "
                             f"got {self.ramp_duration}")
        if self.ramp_steps <= 0:
            raise ValueError(f"'ramp_steps' must be > 0, "
                             f"got {self.ramp_steps}")
        if self.play_duration < 0:
            raise ValueError(f"'play_duration' must be >= 0, "
                             f"got {self.play_duration}")

        # Validate entities exist
        self._validate_entities()

        # Detect Music Assistant players and log player types
        ma_players = []
        standard_players = []
        for media_player in self.media_players:
            is_ma = self._is_music_assistant_player(media_player)
            if is_ma:
                ma_players.append(media_player)
                # Verify it's actually a MASS entity by checking attributes
                try:
                    entity_state = self.get_state(media_player, attribute="all")
                    if entity_state and isinstance(entity_state, dict):
                        attrs = entity_state.get("attributes", {})
                        platform = attrs.get("platform", "")
                        if platform != "music_assistant":
                            self.log(f"WARNING: {media_player} is detected as MASS player but platform is '{platform}'. "
                                   f"Ensure you're using the MASS entity (e.g., {media_player}_mass), not the hardware entity.",
                                   level="WARNING")
                except Exception:
                    pass
            else:
                standard_players.append(media_player)

        if ma_players:
            self.log(f"Detected Music Assistant players: {ma_players}", level="INFO")
        if standard_players:
            self.log(f"Detected standard media players: {standard_players}", level="INFO")

        # Auto-detect use_music_assistant if not explicitly set
        if self.use_music_assistant is None:
            self.use_music_assistant = len(ma_players) > 0
            if self.use_music_assistant:
                self.log("Auto-detected Music Assistant usage based on player types", level="INFO")

        # Set up scheduling (T-25):
        # - check_calendar_exception FIRST, not setup_day_schedule -- the
        #   calendar was never consulted at startup, so an AD restart at
        #   06:50 on a holiday started the music anyway (A7 fail-open);
        #   the check ends by calling setup_day_schedule itself.
        # - run_daily UNCONDITIONALLY -- the copied-from-the-sibling code
        #   added an `if self.cal_name` the sibling never had, and
        #   setup_day_schedule's only recurring caller is this daily check:
        #   with no calendar the app played its first day and never again
        #   (A4), which is exactly what the committed config.example.yaml
        #   (calendar commented out) shipped.
        self.log("WakeupMusic app initialized successfully", level="INFO")
        self.run_in(self.check_calendar_exception, 0)
        self.run_daily(self.check_calendar_exception, "03:30:00")


    def _get_config_list(self, key, default):
        """Get configuration parameter as list, handling both list and string inputs."""
        value = self.args.get(key, default)
        if isinstance(value, str):
            return [value]
        elif isinstance(value, list):
            return value
        else:
            return default if value is None else [str(value)]

    def _validate_entities(self):
        """Validate configured entities (T-23/F13).

        strict_entities: true -> a missing entity is a config error and the
        app REFUSES TO LOAD (D1; the watchdog reports failed apps). Default
        false while Music Assistant is deliberately down: warn now, re-check
        once after 60 s so a boot-order race does not cry wolf, ERROR if
        still missing.
        """
        missing = [e for e in self.media_players if self.get_state(e) is None]
        if not missing:
            return
        if self.strict_entities:
            raise ValueError(
                f"media_players not registered in Home Assistant: {missing} "
                f"-- check the config (strict_entities is on)")
        self.log(f"media_players not registered (tolerated, "
                 f"strict_entities off): {missing} -- re-checking in 60s",
                 level="WARNING")
        self.run_in(self._recheck_entities, 60)

    def _recheck_entities(self, kwargs):
        missing = [e for e in self.media_players if self.get_state(e) is None]
        if missing:
            self.log(f"media_players STILL not registered after 60s: "
                     f"{missing} -- a typo here means a silent morning; "
                     f"an intentionally-down integration means this is "
                     f"expected", level="ERROR")

    def _notification_data(self):
        """Companion-app data block (T-52): without a channel the phone's
        disabled default channel discards the notification silently."""
        if not self.notification_channel:
            return {}
        return {"channel": self.notification_channel,
                "priority": self.notification_priority, "ttl": 0}

    def _notify(self, title, message):
        for target in self.notify_targets:
            try:
                self.call_service(f"notify/{target}", title=title,
                                  message=message,
                                  data=self._notification_data())
            except Exception as e:
                self.log(f"notification to {target} failed: {e}",
                         level="ERROR")

    def _ma_domain_registered(self):
        try:
            return any((svc.get("domain") == "music_assistant")
                       for svc in (self.list_services() or []))
        except Exception as e:
            self.log(f"list_services failed: {e}", level="WARNING")
            return True  # do not block playback on an introspection failure

    def _player_usable(self, media_player):
        """(usable, reason). Distinguishes the two failure kinds (T-23):
        not registered at all -> config problem; registered but
        unavailable -> integration down."""
        state = self.get_state(media_player)
        if state is None:
            return False, "not registered in HA -- check config"
        if not ha_states.is_reporting(state):
            return False, f"registered but {state!r} -- integration down"
        if (self._is_music_assistant_player(media_player)
                and not self._ma_domain_registered()):
            return False, "music_assistant domain not registered"
        return True, ""

    def _check_youtube_music_authentication(self, media_player):
        """
        Check YouTube Music authentication status for a media player if available.

        Attempts to determine authentication status by checking entity state.
        Since authentication is handled at the Home Assistant integration level,
        this method gracefully handles cases where authentication status cannot be determined.

        Args:
            media_player (str): The media player entity ID to check

        Returns:
            bool: True if authenticated or status unknown (for backward compatibility),
                  False if authentication issues are detected
        """
        try:
            state = self.get_state(media_player)
            if state is None:
                self.log(f"Media player {media_player} state unavailable, cannot check authentication status", level="INFO")
                return True

            state_lower = str(state).lower() if state else ""
            if state_lower in ['unavailable', 'unknown']:
                self.log(f"Media player {media_player} is unavailable - authentication status cannot be determined", level="WARNING")
                return True

            return True
        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error checking authentication status for {media_player} at line {error_line}: {str(e)}", level="INFO")
            return True

    def _is_music_assistant_player(self, media_player):
        """
        Detect if a media player is a Music Assistant player.

        Checks entity_id patterns (_mass, _ma, ma_ prefix) and entity attributes
        (platform/integration) to identify MASS entities. Falls back to
        configuration flag if detection is uncertain.

        IMPORTANT: MASS creates separate entities from hardware entities.
        Use the MASS entity (e.g., media_player.living_room_mass), not the
        original hardware entity (e.g., media_player.living_room_sonos).

        Args:
            media_player (str): The media player entity ID to check

        Returns:
            bool: True if the player is a Music Assistant player, False otherwise
        """
        # Check cache first (if initialized)
        if hasattr(self, 'ma_player_cache') and media_player in self.ma_player_cache:
            return self.ma_player_cache[media_player]

        # Check entity_id patterns (MASS entities typically have _mass suffix, _ma suffix, or ma_ prefix)
        entity_name = media_player.replace("media_player.", "")
        if entity_name.endswith("_mass") or entity_name.endswith("_ma") or entity_name.startswith("ma_"):
            result = True
            if hasattr(self, 'ma_player_cache'):
                self.ma_player_cache[media_player] = result
            return result

        # Check if explicitly configured
        if self.use_music_assistant is not None:
            # If use_music_assistant is True, assume all players are MA players
            # If False, assume none are
            result = self.use_music_assistant
            if hasattr(self, 'ma_player_cache'):
                self.ma_player_cache[media_player] = result
            return result

        # Try to check entity attributes to identify MASS entities
        try:
            entity_state = self.get_state(media_player, attribute="all")
            if entity_state and isinstance(entity_state, dict):
                attrs = entity_state.get("attributes", {})
                # Check platform attribute - MASS entities have platform "music_assistant"
                platform = attrs.get("platform", "")
                if platform == "music_assistant":
                    result = True
                    if hasattr(self, 'ma_player_cache'):
                        self.ma_player_cache[media_player] = result
                    return result
                # Check if entity has MASS-specific attributes
                # MASS entities may have specific source_list or supported_features
                # This is a fallback heuristic
        except Exception as e:
            # If we can't check attributes, log but don't fail
            self.log(f"Could not check attributes for {media_player}: {e}", level="INFO")

        # Default to False if uncertain
        # WARNING: If entity is not detected as MASS but should be, set use_music_assistant=True
        result = False
        if hasattr(self, 'ma_player_cache'):
            self.ma_player_cache[media_player] = result
        return result

    def _normalize_media_source_for_ma(self, media_source):
        """
        Normalize media source format for universal compatibility.

        Converts Spotify URI formats to Spotify URLs which are universally supported
        by both standard players and Music Assistant players without triggering
        internal routing issues.

        Args:
            media_source (str): The media source to normalize

        Returns:
            str: Normalized media source (Spotify URLs or original format)
        """
        if not media_source or not isinstance(media_source, str):
            return media_source

        # Convert all Spotify URI formats to Spotify URLs for universal compatibility
        # URLs work with both standard players and Music Assistant players
        if media_source.startswith("spotify:playlist:") or media_source.startswith("spotify://playlist:"):
            playlist_id = media_source.replace("spotify:playlist:", "").replace("spotify://playlist:", "").replace("spotify://playlist/", "")
            return f"https://open.spotify.com/playlist/{playlist_id}"
        elif media_source.startswith("spotify:album:") or media_source.startswith("spotify://album:"):
            album_id = media_source.replace("spotify:album:", "").replace("spotify://album:", "").replace("spotify://album/", "")
            return f"https://open.spotify.com/album/{album_id}"
        elif media_source.startswith("spotify:artist:") or media_source.startswith("spotify://artist:"):
            artist_id = media_source.replace("spotify:artist:", "").replace("spotify://artist:", "").replace("spotify://artist/", "")
            return f"https://open.spotify.com/artist/{artist_id}"
        elif media_source.startswith("spotify:track:") or media_source.startswith("spotify://track:"):
            track_id = media_source.replace("spotify:track:", "").replace("spotify://track:", "").replace("spotify://track/", "")
            return f"https://open.spotify.com/track/{track_id}"
        elif media_source.startswith("spotify://playlist/") or media_source.startswith("spotify://album/") or media_source.startswith("spotify://artist/") or media_source.startswith("spotify://track/"):
            # Already in spotify:// format, convert to URL
            if media_source.startswith("spotify://playlist/"):
                playlist_id = media_source.replace("spotify://playlist/", "")
                return f"https://open.spotify.com/playlist/{playlist_id}"
            elif media_source.startswith("spotify://album/"):
                album_id = media_source.replace("spotify://album/", "")
                return f"https://open.spotify.com/album/{album_id}"
            elif media_source.startswith("spotify://artist/"):
                artist_id = media_source.replace("spotify://artist/", "")
                return f"https://open.spotify.com/artist/{artist_id}"
            elif media_source.startswith("spotify://track/"):
                track_id = media_source.replace("spotify://track/", "")
                return f"https://open.spotify.com/track/{track_id}"

        # Spotify URLs (https://open.spotify.com/...) are already in correct format
        # Other formats (YouTube Music, HTTP/HTTPS, library://) are passed as-is
        return media_source

    def _is_youtube_music_url(self, url):
        """
        Check if a URL is a YouTube Music URL.

        Supports the following formats:
        - Full URLs: https://music.youtube.com/playlist?list=PLAYLIST_ID
        - Full URLs: https://music.youtube.com/watch?v=VIDEO_ID
        - Full URLs: https://music.youtube.com/album/ALBUM_ID
        - Simplified: youtube_music:playlist:PLAYLIST_ID
        - Simplified: youtube_music:track:TRACK_ID
        - Simplified: youtube_music:album:ALBUM_ID

        Args:
            url (str): The URL or identifier to check

        Returns:
            bool: True if the URL is a YouTube Music URL, False otherwise
        """
        if not url or not isinstance(url, str):
            return False

        url_lower = url.lower().strip()

        # Check for simplified format: youtube_music:type:id
        if url_lower.startswith("youtube_music:"):
            parts = url_lower.split(":", 2)
            if len(parts) >= 3 and parts[1] in ["playlist", "track", "album"]:
                return True

        # Check for full YouTube Music URLs
        if "music.youtube.com" in url_lower:
            # Playlist format: https://music.youtube.com/playlist?list=...
            if "/playlist" in url_lower and "list=" in url_lower:
                return True
            # Track format: https://music.youtube.com/watch?v=...
            if "/watch" in url_lower and "v=" in url_lower:
                return True
            # Album format: https://music.youtube.com/album/...
            if "/album/" in url_lower:
                return True

        return False

    def check_calendar_exception(self, kwargs):
        """Check calendar exception (startup + daily 03:30) and cache it."""
        self.calendar_exception_cached = self._read_calendar_exception()
        if self.calendar_exception_cached:
            self.log("Calendar exception active")
        self.setup_day_schedule()

    def _read_calendar_exception(self):
        """True only when the calendar literally reads 'on' (T-25/A7).

        The old `!= "off"` failed CLOSED on breakage: a renamed, deleted or
        momentarily unavailable calendar read None/'unavailable', counted as
        an active exception, and silently disabled the alarm indefinitely.
        Owner decision 2026-08-30 (shared with the sibling light app, T-33):
        WAKE/PLAY ANYWAY, AND NOTIFY -- only the literal 'on' suppresses.
        """
        if not self.cal_entity:
            return False
        state = self.get_state(self.cal_entity)
        if state == "on":
            return True
        if state != "off":
            self.log(
                f"calendar {self.cal_entity} reads {state!r} -- ambiguous, "
                f"proceeding WITH the wakeup music (owner decision "
                f"2026-08-30) and notifying", level="ERROR",
            )
            self._notify_calendar_ambiguity(state)
        return False

    def _notify_calendar_ambiguity(self, state):
        """At most once per day; same posture as the light app."""
        today = self.get_now().date()
        if self._ambiguity_notified_on == today:
            return
        self._ambiguity_notified_on = today
        self._notify(
            "Väckningsmusiken: kalendern gick inte att läsa",
            f"{self.cal_entity} är {state!r}. Musiken kör ändå (hellre en "
            f"väckning för mycket än en missad skolmorgon).")

    def get_today_schedule(self, now: datetime = None) -> Optional[Dict]:
        """Get today's schedule times as datetime objects"""
        if now is None:
            now = self.get_now()

        dayname = now.strftime("%A").lower()
        day_config = self.days.get(dayname, {})

        if not day_config.get("active", False):
            return None

        try:
            times = {}
            # Start time is required
            start_str = day_config.get("start", "06:20")
            hour, minute = map(int, start_str.split(":"))
            times["start"] = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            # Turnoff time is optional
            if "turnoff" in day_config:
                turnoff_str = day_config.get("turnoff")
                hour, minute = map(int, turnoff_str.split(":"))
                times["turnoff"] = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
                # T-27/A10: a turnoff at or before start means "tomorrow" --
                # start 22:00 / turnoff 00:30 used to compute a negative
                # delay and stop after one second of music. Known limit,
                # documented: a restart AFTER midnight inside a crossed
                # window does not resume (yesterday's schedule is not
                # consulted).
                if times["turnoff"] <= times["start"]:
                    times["turnoff"] += timedelta(days=1)
            return times
        except (ValueError, AttributeError):
            self.log(f"Error parsing time format for {dayname}", level="ERROR")
            return None

    def setup_day_schedule(self, kwargs=None):
        """Setup the schedule for the current day"""
        # Cancel existing timer
        if self.active_timer:
            self.cancel_timer(self.active_timer)
            self.active_timer = None

        if self.calendar_exception_cached:
            return

        now = self.get_now()
        schedule = self.get_today_schedule(now)
        if not schedule:
            return

        start_time = schedule['start']
        turnoff_time = schedule.get('turnoff')

        if now < start_time:
            # Epoch difference, not aware-datetime subtraction: same-zone
            # aware subtraction is wall-clock arithmetic and lies across
            # the DST fold (T-07 convention).
            delay = start_time.timestamp() - now.timestamp()
            self.log(f"Scheduling music start in {delay:.0f} seconds")
            self.active_timer = self.run_in(self._start_wakeup_music, delay)
        elif turnoff_time and now >= turnoff_time:
            # Past turnoff time, no action needed
            return
        else:
            # Start time has passed, start music immediately
            self.log("Starting wakeup music immediately")
            self._start_wakeup_music()

    def _players_in_scope(self):
        """The players this app actually STARTED (T-26).

        The write path (ramp, fade-out, stop) used to iterate every
        CONFIGURED player: the bedroom starts, the kitchen fails offline,
        and the app still ramps the kitchen 0.0 -> 0.5 and media_stops it
        at 07:10 -- hijacking a family member's 06:55 podcast if they
        switched it on themselves. Fallback to the configured list only in
        the is-playing-but-list-empty state, which should be unreachable
        now that nothing clears the list mid-play.
        """
        if self.active_media_players:
            return list(self.active_media_players)
        if self.is_playing:
            self.log("active_media_players empty while playing -- falling "
                     "back to configured list", level="WARNING")
            return list(self.media_players)
        return []

    def _end_playback(self, reason, stop_media=True):
        """The ONE exit from the playing state (T-21).

        The app used to have more abort routes than restore routes: six
        reachable paths started playback and abandoned it with no stop
        timer, no volume restore -- and two of them discarded
        original_volumes under a comment claiming "we never changed them"
        (false: the volume is set to initial_volume before every play
        attempt). Any day that aborted left the speakers at initial_volume,
        and the next day's store recorded THAT as original -- with the live
        initial_volume of 0.0 the ratchet ends at a permanently muted
        kitchen speaker that stops answering voice queries. Every exit now
        funnels through here.
        """
        self.log(f"Ending playback: {reason}", level="INFO")
        for attr in ("current_volume_handle", "fadeout_volume_handle",
                     "stop_playback_handle"):
            handle = getattr(self, attr, None)
            if handle:
                try:
                    self.cancel_timer(handle, silent=True)
                except Exception:
                    pass
                setattr(self, attr, None)
        if stop_media:
            for media_player in self.active_media_players:
                try:
                    self.call_service("media_player/media_stop",
                                      entity_id=media_player)
                except Exception as e:
                    self.log(f"media_stop on {media_player} failed: {e}",
                             level="WARNING")
        self._restore_original_volumes()
        self.active_media_players = []
        self.is_playing = False

    def _start_wakeup_music(self, kwargs=None):
        """Start wakeup music playback on all configured media players."""
        # Atomic check-and-set to prevent race conditions
        if self.is_playing:
            self.log("Wakeup music already playing, skipping", level="INFO")
            return

        # Set flag immediately to prevent race conditions
        self.is_playing = True
        self.error_state = False
        self.active_media_players = []

        # Cancel any existing stop timer and fade-out
        if self.stop_playback_handle:
            self.cancel_timer(self.stop_playback_handle)
            self.stop_playback_handle = None
        if self.fadeout_volume_handle:
            self.cancel_timer(self.fadeout_volume_handle)
            self.fadeout_volume_handle = None

        try:
            # Get today's schedule to check for turnoff time
            schedule = self.get_today_schedule()
            turnoff_time = schedule.get('turnoff') if schedule else None

            # T-23: usable players only, decided BEFORE any volume write.
            usable = []
            for media_player in self.media_players:
                ok, reason = self._player_usable(media_player)
                if ok:
                    usable.append(media_player)
                else:
                    self.log(f"skipping {media_player}: {reason}",
                             level="WARNING")
            if not usable:
                self.log("No usable media players -- the wakeup alarm will "
                         "NOT fire", level="ERROR")
                self._notify(
                    "Väckningsmusiken startade inte",
                    "Ingen av spelarna gick att använda -- "
                    + "; ".join(f"{mp}: {self._player_usable(mp)[1]}"
                                for mp in self.media_players))
                self.error_state = True
                self.is_playing = False
                return

            # Stop any existing playback on media players
            self._stop_existing_playback()

            # Store original volume levels before any volume changes occur
            self._store_original_volumes()

            # Track successful playback starts
            playback_success = False
            self.log(f"Attempting to start playback on {len(usable)} usable media player(s): {usable}", level="INFO")

            for media_player in usable:
                self.log(f"Starting playback on {media_player}...", level="INFO")
                self.log(f"ABOUT TO CALL _play_music_on_player for {media_player}", level="INFO")
                result = self._play_music_on_player(media_player)
                self.log(f"_play_music_on_player returned: {result} for {media_player}", level="INFO")
                if result:
                    playback_success = True
                    self.active_media_players.append(media_player)
                    self.log(f"✓ Successfully started playback on {media_player} (added to active players)", level="INFO")
                else:
                    self.log(f"✗ Failed to start playback on {media_player}", level="WARNING")

            self.log(f"Playback start summary: {len(self.active_media_players)}/{len(self.media_players)} players started successfully", level="INFO")
            self.log(f"Active media players: {self.active_media_players}", level="INFO")

            # Only start ramping if at least one player started successfully
            if playback_success:
                # T-21: the stop timer arms at PLAYBACK START, not at ramp
                # completion -- it must exist even if the ramp never
                # finishes. A stop that cannot be armed is a hard abort.
                if not self._schedule_playback_stop(turnoff_time=turnoff_time):
                    self.error_state = True
                    self._end_playback("stop timer failed to arm")
                    return
                self.log("Scheduling playback verification in 2 seconds...", level="INFO")
                self.run_in(self._verify_and_start_ramp, 2, turnoff_time=turnoff_time)
            else:
                self.log("No media players started successfully, aborting wakeup music", level="ERROR")
                self.error_state = True
                # T-21: restore, don't discard -- volume_set already ran on
                # every play attempt, so "we never changed them" was false.
                self._end_playback("no players started", stop_media=False)

        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error starting wakeup music at line {error_line}: {str(e)}", level="ERROR")
            self.log(traceback.format_exc(), level="ERROR")
            self.error_state = True
            self._end_playback("exception during start")

    def _stop_existing_playback(self):
        """Stop any existing playback on configured media players."""
        for media_player in self.media_players:
            try:
                state = self.get_state(media_player)
                if ha_states.is_reporting(state) and state not in ('idle', 'off'):
                    self.call_service("media_player/media_stop", entity_id=media_player)
                    self.log(f"Stopped existing playback on {media_player}", level="INFO")
            except Exception as e:
                error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                self.log(f"Error stopping playback on {media_player} at line {error_line}: {str(e)}", level="WARNING")

    def _store_original_volumes(self):
        """Store original volume levels for all media players before playback starts."""
        self.original_volumes = {}
        for media_player in self.media_players:
            try:
                state = self.get_state(media_player, attribute="all")
                if state and isinstance(state, dict):
                    attributes = state.get("attributes", {})
                    volume_level = attributes.get("volume_level")
                    if volume_level is not None:
                        self.original_volumes[media_player] = float(volume_level)
                        self.log(f"Stored original volume for {media_player}: {volume_level:.3f}", level="INFO")
                    else:
                        self.original_volumes[media_player] = None
                        self.log(f"Volume level not available for {media_player}, storing None", level="WARNING")
                else:
                    self.original_volumes[media_player] = None
                    self.log(f"State not available for {media_player}, storing None", level="WARNING")
            except Exception as e:
                error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                self.original_volumes[media_player] = None
                self.log(f"Error storing volume for {media_player} at line {error_line}: {str(e)}", level="WARNING")

    def _restore_original_volumes(self):
        """Restore original volume levels for all media players after playback stops."""
        if not self.original_volumes:
            self.log("No original volumes to restore", level="INFO")
            return

        self.log("Restoring original volumes for media players", level="INFO")
        for media_player, volume_level in self.original_volumes.items():
            if volume_level is None:
                self.log(f"Skipping volume restoration for {media_player} (volume was not stored)", level="INFO")
                continue

            try:
                self.call_service(
                    "media_player/volume_set",
                    entity_id=media_player,
                    volume_level=volume_level
                )
                self.log(f"Restored original volume for {media_player}: {volume_level:.3f}", level="INFO")
            except Exception as e:
                error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                self.log(f"Error restoring volume for {media_player} at line {error_line}: {str(e)}", level="WARNING")

        # Clear the dictionary after restoration
        self.original_volumes = {}

    def _verify_and_start_ramp(self, kwargs):
        """
        Verify playback started and start volume ramp.

        This is called with a delay to allow Music Assistant players time to
        transition to playing state after the service call returns.
        """
        try:
            turnoff_time = kwargs.get("turnoff_time") if kwargs else None
            self.log(f"Starting playback verification (first attempt) - active players: {self.active_media_players}", level="INFO")

            verification_result = self._verify_playback_started()
            self.log(f"Playback verification result (first attempt): {verification_result}", level="INFO")

            if verification_result:
                self.log("Playback verified successfully, starting volume ramp", level="INFO")
                self._start_volume_ramp(turnoff_time=turnoff_time)
            else:
                # Retry verification once more after another delay
                self.log("Playback not yet started, retrying verification in 2 seconds...", level="WARNING")
                self.run_in(self._verify_and_start_ramp_retry, 2, turnoff_time=turnoff_time)
        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error in verify and start ramp at line {error_line}: {str(e)}", level="ERROR")
            self.log(traceback.format_exc(), level="ERROR")
            self.error_state = True
            self._end_playback("exception during verification")

    def _verify_and_start_ramp_retry(self, kwargs):
        """
        Final retry of playback verification before aborting.
        """
        try:
            turnoff_time = kwargs.get("turnoff_time") if kwargs else None
            self.log(f"Starting playback verification (retry attempt) - active players: {self.active_media_players}", level="INFO")

            verification_result = self._verify_playback_started()
            self.log(f"Playback verification result (retry attempt): {verification_result}", level="INFO")

            if verification_result:
                self.log("Playback verified successfully on retry, starting volume ramp", level="INFO")
                self._start_volume_ramp(turnoff_time=turnoff_time)
            else:
                self.log("Playback verification failed after retries, aborting", level="ERROR")
                self.error_state = True
                self._end_playback("verification failed after retries")
        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error in verify and start ramp retry at line {error_line}: {str(e)}", level="ERROR")
            self.log(traceback.format_exc(), level="ERROR")
            self.error_state = True
            self._end_playback("exception during verification retry")

    def _verify_playback_started(self):
        """
        Verify that playback actually started on at least one media player.

        Returns:
            bool: True if playback is confirmed on at least one player
        """
        try:
            self.log(f"Verifying playback for {len(self.active_media_players)} active media player(s)", level="INFO")

            if not self.active_media_players:
                self.log("No active media players to verify - verification failed", level="WARNING")
                return False

            for media_player in self.active_media_players:
                try:
                    state = self.get_state(media_player)
                    is_ma_player = self._is_music_assistant_player(media_player)

                    self.log(f"Checking {media_player}: state='{state}', is_ma_player={is_ma_player}", level="INFO")

                    # Check if player is in a playing state
                    # Include additional states that indicate playback is starting/active
                    if state in ['playing', 'buffering', 'loading']:
                        self.log(f"✓ Verified playback started on {media_player} (state: {state})", level="INFO")
                        return True

                    # T-20/F12: the MA-lenient branch (any state outside
                    # idle/off/unavailable/unknown "counted as playing" --
                    # including paused and standby) is gone: the service
                    # result is now the authoritative success signal, so
                    # verification can afford to be strict.
                    self.log(f"✗ {media_player} not in a playing state "
                             f"(state: '{state}', is_ma={is_ma_player})",
                             level="WARNING")

                except Exception as e:
                    error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                    self.log(f"Error checking state for {media_player} at line {error_line}: {str(e)}", level="WARNING")
                    continue

            # Log failure with states for debugging
            try:
                states = {}
                for mp in self.active_media_players:
                    try:
                        states[mp] = self.get_state(mp)
                    except Exception:
                        states[mp] = "error_getting_state"
                self.log(f"✗ Playback verification failed - all player states: {states}", level="ERROR")
            except Exception as e:
                self.log(f"Error logging player states: {str(e)}", level="WARNING")

            return False
        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error verifying playback at line {error_line}: {str(e)}", level="ERROR")
            self.log(traceback.format_exc(), level="ERROR")
            # T-20/F12: an unverifiable claim is NOT a success. The old
            # code returned True here ("better than failing") -- which is
            # how a silent morning reports itself as a working one.
            return False

    def _service_result_ok(self, result, what):
        """The truth about a call_service call (T-20).

        AppDaemon 4.5.x NEVER raises on an HA-side failure: call_service
        returns a dict {"success": bool, "ad_status": "OK"|"TIMEOUT"|...},
        and on rejection HA's own {"success": false, "error": {...}} comes
        back in that dict. Three failure shapes, none an exception:
        - None: the hass_check decorator swallowed the call because the HA
          plugin is disconnected (the old code read that as success);
        - ad_status != "OK": AppDaemon-side timeout;
        - success is not True: HA rejected the call (the expired-Spotify-
          token morning: the app used to log a success and ramp a silent
          speaker for 15 minutes).
        NB return_response is unrelated to success -- never gate on it.
        """
        if result is None:
            self.log(f"{what}: no result -- HA plugin disconnected "
                     f"(hass_check swallowed the call)", level="ERROR")
            return False
        if not isinstance(result, dict):
            self.log(f"{what}: unexpected result {result!r}", level="ERROR")
            return False
        if result.get("ad_status") != "OK":
            self.log(f"{what}: AppDaemon status "
                     f"{result.get('ad_status')!r} (timeout?)", level="ERROR")
            return False
        if result.get("success") is not True:
            err = result.get("error") or {}
            self.log(f"{what}: HA rejected the call -- "
                     f"code={err.get('code')!r} "
                     f"message={err.get('message')!r}", level="ERROR")
            return False
        return True

    def _play_music_on_player(self, media_player):
        """
        Start music playback on a specific media player with retry logic.

        Uses music_assistant/play_media service for MASS players and
        standard media_player/play_media service for standard players.

        Returns:
            bool: True if playback started successfully, False otherwise
        """
        # TEST LOG - should appear first - NO TRY BLOCK
        self.log("=== _play_music_on_player ENTRY ===", level="INFO")
        self.log(f"Method called with media_player={media_player}", level="INFO")
        try:

            # Check if this is a Music Assistant player
            self.log(f"[WEBSOCKET] About to check if {media_player} is MASS player", level="INFO")
            is_ma_player = self._is_music_assistant_player(media_player)
            self.log(f"[WEBSOCKET] _play_music_on_player called for {media_player}, is_ma_player={is_ma_player}", level="INFO")
        except Exception as entry_error:
            self.log(f"[WEBSOCKET] ERROR in entry code: {entry_error}", level="ERROR")
            self.log(traceback.format_exc(), level="ERROR")
            raise

        # T-23 belt: state can change between the start-time filter and
        # this call -- never write a volume to an unusable player.
        ok, reason = self._player_usable(media_player)
        if not ok:
            self.log(f"not playing on {media_player}: {reason}",
                     level="WARNING")
            return False

        max_retries = 2
        retry_count = 0
        # Check if this is YouTube Music (cache result to avoid duplicate calls)
        is_youtube_music = self._is_youtube_music_url(self.music_source)

        while retry_count <= max_retries:
            self.log(f"[WEBSOCKET] Starting playback attempt {retry_count + 1}/{max_retries + 1} for {media_player}", level="INFO")
            try:
                # Set initial volume
                self.log(f"[WEBSOCKET] Setting initial volume to {self.initial_volume} on {media_player}", level="INFO")
                self.call_service(
                    "media_player/volume_set",
                    entity_id=media_player,
                    volume_level=self.initial_volume
                )
                self.log(f"[WEBSOCKET] Volume set completed for {media_player}", level="INFO")

                if is_ma_player:
                    self.log(f"[WEBSOCKET] Entering MASS player code path for {media_player}", level="INFO")
                    # Use dedicated music_assistant/play_media service for MASS players
                    # IMPORTANT: Music Assistant DOES NOT support URLs (http://, https://).
                    # It requires URI format (spotify://, library://, etc.)
                    # Keep the original URI format and only normalize colons to slashes
                    ma_source = self.music_source
                    self.log(f"[WEBSOCKET] Original music_source before normalization: '{ma_source}'", level="INFO")

                    # Normalize URI format: convert spotify:playlist: to spotify://playlist/
                    # This ensures correct slash format while preserving URI structure
                    if "spotify:playlist:" in ma_source:
                        ma_source = ma_source.replace("spotify:playlist:", "spotify://playlist/")
                    elif "spotify:track:" in ma_source:
                        ma_source = ma_source.replace("spotify:track:", "spotify://track/")
                    elif "spotify:album:" in ma_source:
                        ma_source = ma_source.replace("spotify:album:", "spotify://album/")
                    elif "spotify:artist:" in ma_source:
                        ma_source = ma_source.replace("spotify:artist:", "spotify://artist/")
                    # Handle already-formatted URIs with colons (spotify://playlist: -> spotify://playlist/)
                    elif "spotify://playlist:" in ma_source:
                        ma_source = ma_source.replace("spotify://playlist:", "spotify://playlist/")
                    elif "spotify://track:" in ma_source:
                        ma_source = ma_source.replace("spotify://track:", "spotify://track/")
                    elif "spotify://album:" in ma_source:
                        ma_source = ma_source.replace("spotify://album:", "spotify://album/")
                    elif "spotify://artist:" in ma_source:
                        ma_source = ma_source.replace("spotify://artist:", "spotify://artist/")
                    # If it's a URL, convert back to URI format (for cases where config has URL)
                    elif ma_source.startswith("https://open.spotify.com/"):
                        if "/playlist/" in ma_source:
                            playlist_id = ma_source.split("/playlist/")[1].split("?")[0]
                            ma_source = f"spotify://playlist/{playlist_id}"
                        elif "/track/" in ma_source:
                            track_id = ma_source.split("/track/")[1].split("?")[0]
                            ma_source = f"spotify://track/{track_id}"
                        elif "/album/" in ma_source:
                            album_id = ma_source.split("/album/")[1].split("?")[0]
                            ma_source = f"spotify://album/{album_id}"
                        elif "/artist/" in ma_source:
                            artist_id = ma_source.split("/artist/")[1].split("?")[0]
                            ma_source = f"spotify://artist/{artist_id}"
                    # For library:// and other MASS URIs, pass through as-is
                    # (they should already be in correct format)

                    self.log(f"[MASS] Original music_source: '{self.music_source}'", level="INFO")
                    self.log(f"[MASS] Normalized URI for MASS: '{ma_source}'", level="INFO")
                    self.log(f"[MASS] Preparing music_assistant/play_media service call", level="INFO")

                    service_params = {
                        "entity_id": media_player,
                        "media_id": ma_source,  # Use the raw URI here, not URL
                        "enqueue": self.enqueue
                    }
                    if self.radio_mode:
                        service_params["radio_mode"] = True
                    if self.music_assistant_config_entry_id:
                        service_params["config_entry_id"] = self.music_assistant_config_entry_id

                    self.log(f"[MASS] Service: music_assistant/play_media", level="INFO")
                    self.log(f"[MASS] Parameters: {service_params}", level="INFO")

                    # Log exact websocket payload that will be sent
                    try:
                        websocket_payload = {
                            "type": "call_service",
                            "domain": "music_assistant",
                            "service": "play_media",
                            "service_data": service_params
                        }
                        payload_json = json.dumps(websocket_payload, indent=2)
                        params_json = json.dumps(service_params, indent=2)
                        self.log(f"[WEBSOCKET] MASS payload to be sent: {payload_json}", level="INFO")
                        self.log(f"[WEBSOCKET] MASS service string: 'music_assistant/play_media'", level="INFO")
                        self.log(f"[WEBSOCKET] MASS service_data: {params_json}", level="INFO")
                    except Exception as json_error:
                        self.log(f"[WEBSOCKET] Error serializing payload: {json_error}", level="ERROR")
                        self.log(f"[WEBSOCKET] service_params dict: {service_params}", level="INFO")

                    self.log(f"[MASS] Calling music_assistant/play_media for MASS player with URI: '{ma_source}'", level="INFO")

                    result = self.call_service(
                        "music_assistant/play_media", **service_params)
                    if not self._service_result_ok(
                            result, f"music_assistant/play_media on {media_player}"):
                        raise RuntimeError("service call failed (see above)")
                    self.log(f"[MASS] Service call succeeded. Result: {result}", level="INFO")
                else:
                    # Use standard media_player/play_media for non-MASS players
                    # Convert to Spotify URLs for universal compatibility
                    normalized_source = self._normalize_media_source_for_ma(self.music_source)
                    if normalized_source != self.music_source:
                        self.log(f"Normalized media source: '{self.music_source}' -> '{normalized_source}'", level="INFO")

                    self.log(f"[Standard] Original music_source: '{self.music_source}'", level="INFO")
                    self.log(f"[Standard] Normalized source: '{normalized_source}'", level="INFO")
                    self.log(f"[Standard] Preparing media_player/play_media service call", level="INFO")

                    service_params = {
                        "entity_id": media_player,
                        "media_content_id": normalized_source,
                        "media_content_type": "music"
                    }
                    self.log(f"[Standard] Service: media_player/play_media", level="INFO")
                    self.log(f"[Standard] Parameters: {service_params}", level="INFO")

                    # Log exact websocket payload that will be sent
                    websocket_payload = {
                        "type": "call_service",
                        "domain": "media_player",
                        "service": "play_media",
                        "service_data": service_params
                    }
                    self.log(f"[WEBSOCKET] Standard payload to be sent: {json.dumps(websocket_payload, indent=2)}", level="INFO")
                    self.log(f"[WEBSOCKET] Standard service string: 'media_player/play_media'", level="INFO")
                    self.log(f"[WEBSOCKET] Standard service_data: {json.dumps(service_params, indent=2)}", level="INFO")

                    self.log(f"Calling media_player/play_media with media_content_id: '{normalized_source}'", level="INFO")

                    result = self.call_service(
                        "media_player/play_media", **service_params)
                    if not self._service_result_ok(
                            result, f"media_player/play_media on {media_player}"):
                        raise RuntimeError("service call failed (see above)")
                    self.log(f"[Standard] Service call succeeded. Result: {result}", level="INFO")

                if is_ma_player:
                    self.log(f"Started Music Assistant playback on {media_player}", level="INFO")
                elif is_youtube_music:
                    self.log(f"Started YouTube Music playback on {media_player}", level="INFO")
                else:
                    self.log(f"Started music playback on {media_player}", level="INFO")
                return True

            except Exception as e:
                # T-20: the ~130-line MASS/YouTube error classifier and the
                # [WEBSOCKET ERROR] payload reconstruction that lived here
                # were unreachable for their intended purpose -- call_service
                # never raises on HA-side failures; the result dict (checked
                # above) is the authoritative signal. What CAN raise here is
                # our own RuntimeError from that check, or a programming
                # error, and both get the same honest treatment.
                retry_count += 1
                error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                msg = (f"playback attempt on {media_player} failed at line "
                       f"{error_line}: {type(e).__name__}: {e}")
                if retry_count <= max_retries:
                    backoff = 2 * retry_count
                    self.log(f"{msg} -- retrying in {backoff}s "
                             f"({retry_count}/{max_retries})", level="WARNING")
                    time.sleep(backoff)
                else:
                    self.log(msg, level="ERROR")
                    return False

        return False

    def _start_volume_ramp(self, turnoff_time=None):
        """Start gradual volume increase (ramping)."""
        try:
            # Cancel any existing ramp
            if self.current_volume_handle:
                self.cancel_timer(self.current_volume_handle)

            # T-22/A9: clamp the ramp to the time actually remaining --
            # a late start (AD restart at 07:02 in a 06:40-07:10 window)
            # used to run the full ramp_duration and overshoot turnoff by
            # seven minutes at full volume.
            effective_ramp = self.ramp_duration
            if turnoff_time is not None:
                remaining = turnoff_time.timestamp() - time.time()
                if remaining < self.ramp_duration:
                    effective_ramp = max(remaining, 10.0)
                    self.log(f"Clamping ramp to {effective_ramp:.0f}s -- "
                             f"turnoff is closer than ramp_duration",
                             level="WARNING")

            # Calculate volume increment per step
            volume_diff = self.target_volume - self.initial_volume
            step_duration = effective_ramp / self.ramp_steps
            volume_increment = volume_diff / self.ramp_steps

            # Validate step_duration is reasonable (at least 0.1 seconds)
            if step_duration < 0.1:
                msg = (f"Warning: step_duration ({step_duration}s) is very small, "
                       f"using minimum 0.1s")
                self.log(msg, level="WARNING")
                step_duration = 0.1

            current_volume = self.initial_volume
            step = 0

            def ramp_step(kwargs):
                nonlocal current_volume, step
                try:
                    step += 1
                    current_volume += volume_increment

                    # Ensure we don't exceed target volume
                    if current_volume > self.target_volume:
                        current_volume = self.target_volume

                    # T-26: only the players this app started
                    for media_player in self._players_in_scope():
                        try:
                            self.call_service(
                                "media_player/volume_set",
                                entity_id=media_player,
                                volume_level=current_volume
                            )
                        except Exception as e:
                            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                            msg = (f"Error setting volume on {media_player} at line "
                                   f"{error_line}: {str(e)}")
                            self.log(msg, level="WARNING")

                    # Schedule next step if not at target
                    if step < self.ramp_steps and current_volume < self.target_volume:
                        self.current_volume_handle = self.run_in(ramp_step, step_duration)
                    else:
                        self.current_volume_handle = None
                        self.error_state = False
                        self.log(f"Volume ramp completed at {self.target_volume}", level="INFO")
                        # T-21: the stop timer was armed at playback start;
                        # arming it again here would double-schedule.

                except Exception as e:
                    error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                    self.log(f"Error in volume ramp step at line {error_line}: {str(e)}", level="ERROR")
                    self.error_state = True
                    self._end_playback("exception in ramp step")

            # Start first ramp step
            self.current_volume_handle = self.run_in(ramp_step, step_duration)
            msg = (f"Started volume ramp from {self.initial_volume} to "
                   f"{self.target_volume} over {self.ramp_duration}s")
            self.log(msg, level="INFO")

        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error starting volume ramp at line {error_line}: {str(e)}", level="ERROR")
            self.error_state = True
            self._end_playback("exception starting ramp")

    def _schedule_playback_stop(self, turnoff_time=None):
        """Schedule playback to stop after play_duration seconds or at
        turnoff_time. Returns True when a stop is armed (T-21: the caller
        aborts playback when it is not -- an unarmed stop timer means music
        that never ends)."""
        try:
            now = self.get_now()
            fadeout_duration = 60  # 1 minute fade-out
            fadeout_steps = 15

            if turnoff_time:
                # Use turnoff_time from schedule if provided (epoch diff,
                # T-07 convention)
                delay = turnoff_time.timestamp() - now.timestamp()
                if delay > fadeout_duration:
                    # Schedule fade-out 1 minute before turnoff
                    fadeout_delay = delay - fadeout_duration
                    self.fadeout_volume_handle = self.run_in(
                        self._start_volume_fadeout,
                        fadeout_delay,
                        end_time=turnoff_time,
                        fadeout_steps=fadeout_steps
                    )
                    self.log(f"Scheduled fade-out to start in {fadeout_delay:.0f} seconds (1 minute before turnoff)", level="INFO")

                    # Schedule actual stop at turnoff time
                    self.stop_playback_handle = self.run_in(
                        self._stop_playback_after_duration,
                        delay,
                        duration_seconds=delay,
                        stop_reason="turnoff_time"
                    )
                    self.log(f"Scheduled playback stop at {turnoff_time.strftime('%H:%M')} (in {delay:.0f} seconds)", level="INFO")
                elif delay > 0:
                    # Less than 1 minute remaining, start fade-out immediately
                    self._start_volume_fadeout(kwargs={"end_time": turnoff_time, "fadeout_steps": fadeout_steps})
                    self.stop_playback_handle = self.run_in(
                        self._stop_playback_after_duration,
                        delay,
                        duration_seconds=delay,
                        stop_reason="turnoff_time"
                    )
                    self.log(f"Scheduled playback stop at {turnoff_time.strftime('%H:%M')} (in {delay:.0f} seconds)", level="INFO")
                else:
                    # Turnoff time has passed, stop immediately
                    self._stop_playback_after_duration(kwargs={"duration_seconds": 0, "stop_reason": "turnoff_time"})
            elif self.play_duration > 0:
                # Use play_duration if no turnoff_time specified
                if self.play_duration > fadeout_duration:
                    # Schedule fade-out 1 minute before end
                    fadeout_delay = self.play_duration - fadeout_duration
                    self.fadeout_volume_handle = self.run_in(
                        self._start_volume_fadeout,
                        fadeout_delay,
                        end_time=None,
                        fadeout_steps=fadeout_steps
                    )
                    self.log(f"Scheduled fade-out to start in {fadeout_delay:.0f} seconds (1 minute before end)", level="INFO")

                # Schedule actual stop
                self.stop_playback_handle = self.run_in(
                    self._stop_playback_after_duration,
                    self.play_duration,
                    duration_seconds=self.play_duration,
                    stop_reason="play_duration"
                )
                self.log(f"Scheduled playback stop in {self.play_duration} seconds ({self.play_duration / 60:.1f} minutes)", level="INFO")
            return True
        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            # T-21: a stop timer that failed to arm is not a warning.
            self.log(f"Error scheduling playback stop at line {error_line}: "
                     f"{str(e)}", level="ERROR")
            return False

    def _start_volume_fadeout(self, kwargs=None):
        """Start gradual volume decrease (fade-out) from current volume to 0.01."""
        try:
            # Handle both direct calls and AppDaemon run_in calls
            if kwargs is None:
                kwargs = {}

            # Cancel any existing fade-out
            if self.fadeout_volume_handle:
                self.cancel_timer(self.fadeout_volume_handle)

            # T-22/F11: read the start volume from a player this app is
            # actually driving; falling back silently to target_volume
            # produced an audible spike at 07:09 when the ramp had only
            # reached 0.2 and player 0 was unreadable.
            current_volume = self.target_volume
            scope = self._players_in_scope()
            probe = scope[0] if scope else None
            if probe:
                try:
                    state = self.get_state(probe, attribute="all")
                    volume_level = (state.get("attributes", {})
                                    .get("volume_level")
                                    if isinstance(state, dict) else None)
                    if volume_level is not None:
                        current_volume = float(volume_level)
                    else:
                        self.log(f"fade-out start volume unreadable from "
                                 f"{probe}; using target_volume "
                                 f"{self.target_volume}", level="WARNING")
                except Exception as e:
                    self.log(f"fade-out start volume read failed on "
                             f"{probe}: {e}; using target_volume",
                             level="WARNING")

            # T-22/A5: derive the fade-out length from the time actually
            # remaining (the end_time kwarg was passed and ignored; the
            # hardcoded 60 made the last step land exactly ON the stop --
            # if the stop won the race it restored volumes and the last
            # fade step then wrote 0.01 over them, permanently).
            fadeout_duration = 60.0
            end_time = kwargs.get("end_time")
            if end_time is not None:
                remaining = end_time.timestamp() - time.time()
                fadeout_duration = max(min(remaining - 2.0, 60.0), 5.0)
            fadeout_steps = kwargs.get("fadeout_steps", 15) if kwargs else 15
            target_fadeout_volume = 0.01  # Very low volume

            # Calculate volume decrement per step
            volume_diff = current_volume - target_fadeout_volume

            # If already at or below target volume, skip fade-out
            if volume_diff <= 0:
                self.log(f"Volume already at or below fade-out target ({current_volume:.3f} <= {target_fadeout_volume:.3f}), skipping fade-out", level="INFO")
                return

            step_duration = fadeout_duration / fadeout_steps
            volume_decrement = volume_diff / fadeout_steps

            # Validate step_duration is reasonable (at least 0.1 seconds)
            if step_duration < 0.1:
                msg = (f"Warning: fade-out step_duration ({step_duration}s) is very small, "
                       f"using minimum 0.1s")
                self.log(msg, level="WARNING")
                step_duration = 0.1

            fadeout_volume = current_volume
            step = 0

            def fadeout_step(kwargs):
                nonlocal fadeout_volume, step
                try:
                    # T-22: same guard the scheduled stop has -- if the
                    # stop already ran, a late fade step must not write
                    # 0.01 over the restored volumes.
                    if not self.is_playing:
                        self.fadeout_volume_handle = None
                        return
                    step += 1
                    fadeout_volume -= volume_decrement

                    # Ensure we don't go below target fadeout volume
                    if fadeout_volume < target_fadeout_volume:
                        fadeout_volume = target_fadeout_volume

                    # T-26: only the players this app started
                    for media_player in self._players_in_scope():
                        try:
                            self.call_service(
                                "media_player/volume_set",
                                entity_id=media_player,
                                volume_level=fadeout_volume
                            )
                        except Exception as e:
                            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                            msg = (f"Error setting fade-out volume on {media_player} at line "
                                   f"{error_line}: {str(e)}")
                            self.log(msg, level="WARNING")

                    # Schedule next step if not at target
                    if step < fadeout_steps and fadeout_volume > target_fadeout_volume:
                        self.fadeout_volume_handle = self.run_in(fadeout_step, step_duration)
                    else:
                        self.fadeout_volume_handle = None
                        self.log(f"Volume fade-out completed at {fadeout_volume:.3f}", level="INFO")
                        self.error_state = False
                        # T-21/T-22: one exit for everything -- cancels the
                        # scheduled stop, media_stops the scope, restores
                        # volumes, clears state.
                        self._end_playback("fade-out complete")

                except Exception as e:
                    error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
                    self.log(f"Error in volume fade-out step at line {error_line}: {str(e)}", level="ERROR")
                    self.fadeout_volume_handle = None

            # Start first fade-out step
            self.fadeout_volume_handle = self.run_in(fadeout_step, step_duration)
            msg = (f"Started volume fade-out from {current_volume:.3f} to "
                   f"{target_fadeout_volume:.3f} over {fadeout_duration}s in {fadeout_steps} steps")
            self.log(msg, level="INFO")

        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error starting volume fade-out at line {error_line}: {str(e)}", level="ERROR")
            self.fadeout_volume_handle = None

    def _stop_playback_after_duration(self, kwargs):
        """Stop playback on all media players after the scheduled duration."""
        try:
            # Check if playback has already been stopped (e.g., by fade-out completion)
            if not self.is_playing:
                self.log("Playback already stopped (likely by fade-out completion), skipping scheduled stop", level="INFO")
                self.stop_playback_handle = None
                return

            # T-22: the stop and the fade-out are mutually exclusive from
            # here on -- a still-scheduled fade step must not fire after
            # the volumes are restored.
            if self.fadeout_volume_handle:
                self.cancel_timer(self.fadeout_volume_handle, silent=True)
                self.fadeout_volume_handle = None

            # Get duration from kwargs if provided, otherwise use play_duration
            duration_seconds = kwargs.get("duration_seconds", self.play_duration) if kwargs else self.play_duration
            stop_reason = kwargs.get("stop_reason", "play_duration") if kwargs else "play_duration"

            if stop_reason == "turnoff_time":
                self.log(f"Stopping playback at scheduled turnoff time (after {duration_seconds:.0f} seconds)", level="INFO")
            else:
                self.log(f"Stopping playback after {duration_seconds:.0f} seconds ({duration_seconds / 60:.1f} minutes)", level="INFO")

            self.error_state = False
            self._end_playback(f"scheduled stop ({stop_reason})")
        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error in playback stop handler at line {error_line}: {str(e)}", level="ERROR")
            self.stop_playback_handle = None
            self.is_playing = False
            self.error_state = True

    def terminate(self):
        """Clean up resources when app is terminated.

        T-21: a reload mid-playback used to cancel every timer and walk
        away -- music playing with nothing left to stop it, and the real
        volumes gone with the process. Fully exception-guarded: an
        exception here blocks the reload.
        """
        try:
            if getattr(self, "is_playing", False):
                self._end_playback("app terminating")

            if self.current_volume_handle:
                self.cancel_timer(self.current_volume_handle)
                self.current_volume_handle = None

            if self.stop_playback_handle:
                self.cancel_timer(self.stop_playback_handle)
                self.stop_playback_handle = None

            if self.fadeout_volume_handle:
                self.cancel_timer(self.fadeout_volume_handle)
                self.fadeout_volume_handle = None

            if self.active_timer:
                self.cancel_timer(self.active_timer)
                self.active_timer = None

            self.log("WakeupMusic app terminated", level="INFO")

        except Exception as e:
            error_line = traceback.extract_tb(e.__traceback__)[-1].lineno
            self.log(f"Error during termination at line {error_line}: {str(e)}", level="ERROR")
