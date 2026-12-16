import multiprocessing
from queue import Empty
import argparse
import time
import datetime
import json
import logging
import os
import shelve

from fs42 import ipc
from fs42 import paths
from fs42 import platform_compat
from fs42.liquid_manager import LiquidManager
from fs42.station_manager import StationManager, StationConfigError
from fs42.timings import MIN_1, DAYS
from fs42.station_player import (
    StationPlayer,
    PlayerState,
    PlayerOutcome,
    update_status_socket,
)
from fs42.reception import (
    ReceptionStatus,
    long_change_effect,
    short_change_effect,
    none_change_effect,
)
from fs42.live_schedule_agent import LiveScheduleAgent
from fs42.command_executor import execute_command

logging.basicConfig(
    format="%(asctime)s %(levelname)s:%(name)s:%(message)s", level=logging.INFO
)


STATE_FILE = "runtime/player_state.json"
# pre-JSON state file - read once to migrate, then left in place so a git rollback still works
LEGACY_STATE_SHELVE = "runtime/player_state.bin"
api_commands_queue: multiprocessing.Queue = None
_exit_requested = False


def request_exit():
    """Ask the main loop to wind down at its next safe point."""
    global _exit_requested
    _exit_requested = True

def _handle_player_command(q_message):
    """Interpret one command aimed at the player.

    Commands reach us two ways: over a multiprocessing.Queue when the player
    started the API itself, and over the sqlite state bus when the supervisor
    runs the API as a separate process.  Same payloads either way.
    """
    command = q_message.get("command", None)
    if not command:
        return None
    match command:
        case "exit":
            return PlayerOutcome(PlayerState.EXIT_COMMAND)
        case "reload_data":
            # Play points are read straight from the database now; nothing to
            # reload in the player.
            pass
        case "guide":
            try:
                c_number = StationManager().guide_config["channel_number"]
                change_request = {"command": "direct", "channel": c_number}
                return PlayerOutcome(PlayerState.CHANNEL_CHANGE, json.dumps(change_request))
            except TypeError:
                logging.getLogger("InputCheck").warning("Guide channel not configured")
        case "ticker":
            if StationManager().server_conf.get("headless"):
                return None
            message = q_message.get("message", None)
            header = q_message.get("header", None)
            style = q_message.get("style", None)
            iterations = q_message.get("iterations", None)
            try:
                # imported here because PySide6 is slow to load
                from fs42.overlay.ticker import run_ticker
            except ModuleNotFoundError:
                logging.getLogger("FieldPlayer").warning("Error importing ticker - is PySide6 installed?")
            else:
                run_ticker(message, header, style, iterations)
        case "play_file":
            file_path = q_message.get("file_path", None)
            return PlayerOutcome(PlayerState.PLAY_FILE, file_path)
        case "break_in":
            return PlayerOutcome(PlayerState.BREAK_IN, q_message.get("file_path"))
        case "parental_digit":
            digit = str(q_message.get("digit", ""))
            return PlayerOutcome(PlayerState.SUCCESS, f"parental_digit:{digit}")
        case "parental_clear":
            return PlayerOutcome(PlayerState.SUCCESS, "parental_clear")
        case "web_key":
            key = q_message.get("key", "")
            return PlayerOutcome(PlayerState.SUCCESS, f"web_key:{key}")
        case "mpv_command":
            action = q_message.get("action", "")
            return PlayerOutcome(PlayerState.SUCCESS, f"mpv_command:{action}")
        case "menu":
            return PlayerOutcome(PlayerState.SUCCESS, "menu:open")
        case "reload_input":
            return PlayerOutcome(PlayerState.SUCCESS, "input:reload")
        case "captions":
            return PlayerOutcome(PlayerState.SUCCESS, "captions:" + ("on" if q_message.get("on") else "off"))
        case "view":
            fullscreen = bool(q_message.get("fullscreen", True))
            return PlayerOutcome(PlayerState.SUCCESS, "view:" + ("fullscreen" if fullscreen else "windowed"))
        case "picture":
            return PlayerOutcome(PlayerState.SUCCESS, "picture:" + json.dumps(
                {"network_name": q_message.get("network_name"), "values": q_message.get("values")}))
        case "video_effects":
            # None -> re-read the saved settings; a dict -> preview these.
            values = q_message.get("values")
            return PlayerOutcome(PlayerState.SUCCESS, "video_effects:" + json.dumps(values))
        case "reload_stations":
            return PlayerOutcome(PlayerState.RELOAD_STATIONS)
        case "tune":
            channel = q_message.get("channel")
            if channel is not None:
                return PlayerOutcome(
                    PlayerState.CHANNEL_CHANGE,
                    json.dumps({"command": "direct", "channel": channel}),
                )
    return None



def _read_legacy_channel_index():
    _l = logging.getLogger("PlayerState")
    try:
        with shelve.open(LEGACY_STATE_SHELVE, flag="r") as s:
            channel_index = s.get("channel_index", 0)
        _l.info(f"Migrated saved channel from {LEGACY_STATE_SHELVE} to {STATE_FILE}")
        return channel_index
    except Exception as e:
        _l.warning(f"Could not read old player state {LEGACY_STATE_SHELVE} ({e}) - starting on the first channel")
        return 0


def load_channel_index():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                channel_index = json.load(f).get("channel_index", 0)
        except Exception as e:
            logging.getLogger("PlayerState").warning(f"Could not read {STATE_FILE} ({e}) - starting on the first channel")
            channel_index = 0
    elif os.path.exists(LEGACY_STATE_SHELVE):
        channel_index = _read_legacy_channel_index()
        save_channel_index(channel_index)
    else:
        channel_index = 0
    return channel_index if isinstance(channel_index, int) else 0


def save_channel_index(channel_index):
    tmp_path = STATE_FILE + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump({"channel_index": channel_index}, f)
    os.replace(tmp_path, STATE_FILE)


def input_check():
    if _exit_requested:
        return PlayerOutcome(PlayerState.EXIT_COMMAND)

    if api_commands_queue:
        q_message = None
        try:
            q_message = api_commands_queue.get(block=False)
        except Empty:
            pass
        if q_message:
            outcome = _handle_player_command(q_message)
            if outcome is not None:
                return outcome

    bus_message = ipc.pop(ipc.TOPIC_PLAYER_CMD, "player")
    if bus_message:
        outcome = _handle_player_command(bus_message)
        if outcome is not None:
            return outcome

    # Channel commands from the web console, the remote and any external
    # script arrive through the state bus (which also drains the legacy
    # runtime/channel.socket file for backwards compatibility).
    if ipc.shutdown_requested():
        return PlayerOutcome(PlayerState.EXIT_COMMAND)

    pending = ipc.pop(ipc.TOPIC_CHANNEL, "player")
    if pending:
        payload = pending.get("payload") if pending.get("command") == "raw" else json.dumps(pending)
        return PlayerOutcome(PlayerState.CHANNEL_CHANGE, payload)
    return None


NO_CHANNELS_STATION = {
    "network_name": "",
    "channel_number": 0,
    "network_type": "standard",
    "hidden": False,
}

NO_CHANNELS_HINT = "No channels yet.  Click this window, then press Escape (or MENU on the phone remote) to add one from a folder of videos."


def _wait_for_first_channel(player, manager, logger):
    """Loop static with a hint until a station exists.

    Returns None once at least one station is configured, or a reason string
    if the player was asked to exit meanwhile.
    """
    static = str(paths.runtime("static.mp4"))
    update_status_socket("no_channels", "", -1)
    while True:
        try:
            player.show_text(NO_CHANNELS_HINT, 3_600_000)
        except Exception:
            pass
        outcome = player.play_and_wait(static)
        if outcome is None:
            continue
        if outcome.status == PlayerState.EXIT_COMMAND:
            return "exit command"
        if outcome.status == PlayerState.RELOAD_STATIONS:
            try:
                player.reload_stations()
            except Exception as e:
                logger.exception(e)
        if len(manager.stations):
            try:
                player.show_text("", 1)
            except Exception:
                pass
            logger.info("First channel configured - starting normal playback")
            return None
        # Channel changes and tunes mean nothing yet; keep waiting.


def standby_image_for(channel_conf):
    return channel_conf.get(
        "standby_image", StationManager().server_conf.get("standby_image", str(paths.runtime("standby.png")))
    )


def wait_for_input(seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        new_state = input_check()
        if new_state is not None:
            return new_state
        time.sleep(0.05)
    return None


def main_loop(transition_fn, shutdown_queue=None, api_proc=None, schedule_lock=None):
    manager = StationManager()
    reception = ReceptionStatus()
    logger = logging.getLogger("MainLoop")
    logger.info("Starting main loop")

    # A fresh install has no channels.  Upstream exits here (and under the
    # supervisor that meant a window flashing every few seconds); instead,
    # sit on static with a hint and keep the menu available so the first
    # channel can be added without leaving the TV.
    no_channels = not len(manager.stations)
    if no_channels:
        logger.warning("No channels configured yet - waiting on static; press Escape to add one")

    channel_index = 0
    # if they specified a start channel, just use that
    start_channel_config = StationManager().server_conf.get("start_channel", None)
    if not start_channel_config:
        use_saved = StationManager().server_conf.get("recall_last_channel", True)
        if use_saved:
            channel_index = ipc.get_state(ipc.KEY_CHANNEL_INDEX, 0)
    else:
        channel_index = manager.index_from_channel(start_channel_config)
        if not channel_index:
            logger.error(f"Start channel specified as {start_channel_config} in main_config.json, but station doesn't exist.")
            logger.warning(f"Attempting fallback to the first channel")
            channel_index = 0

    if channel_index >= len(manager.stations):
        logger.warning("Saved channel index %d is out of range, resetting to 0", channel_index)
        channel_index = 0

    first_station = manager.stations[channel_index] if not no_channels else NO_CHANNELS_STATION
    player = StationPlayer(first_station, input_check)
    if schedule_lock:
        player.schedule_lock = schedule_lock
    # Upstream's schedule agent: its own process, building whatever a
    # channel needs in the background (and topping schedules up).
    schedule_agent = LiveScheduleAgent(manager.server_conf.get("schedule_agent"))
    player.on_play_point = schedule_agent.first_play
    player.attach_osd()
    reception.degrade()
    player.update_filters()
    # No standby card at start-up: the window stays black until the first
    # channel is ready and then fades in (StationPlayer._startup_fade).

    player.load_up()

    def graceful_exit(reason="signal"):
        logger.critical("Shutting down (%s)...", reason)
        try:
            schedule_agent.stop()
        except Exception:
            pass
        player.shutdown()

        update_status_socket("stopped", "", -1)
        # Signal API server to shutdown if running
        if shutdown_queue is not None:
            shutdown_queue.put("shutdown")
        if api_proc is not None:
            api_proc.join(timeout=5)
        logger.info("Shutdown completed as expected")

    # Registered through platform_compat so Windows gets SIGBREAK rather than
    # a SIGTERM handler that is legal to install but never delivered.  The
    # handler only raises a flag; the main loop does the actual teardown, so
    # the process can return an exit code the supervisor can act on instead of
    # calling exit() from inside a signal frame.
    platform_compat.install_shutdown_handlers(lambda signum: request_exit())

    # The start-up video.  A channel change pressed during it is carried
    # into the main loop; an exit ends here.
    intro_outcome = player.play_intro()
    if intro_outcome is not None and intro_outcome.status == PlayerState.EXIT_COMMAND:
        graceful_exit("exit command")
        return 0

    if no_channels:
        outcome = _wait_for_first_channel(player, manager, logger)
        if outcome is not None:
            graceful_exit(outcome)
            return 0
        channel_index = 0
        ipc.set_state(ipc.KEY_CHANNEL_INDEX, 0)
        player.station_config = manager.stations[0]

    channel_conf = manager.stations[channel_index]

    # this is actually the main loop
    player_state = None
    skip_play = False
    if (intro_outcome is not None and not no_channels
            and intro_outcome.status == PlayerState.CHANNEL_CHANGE):
        player_state = intro_outcome
        skip_play = True
    stuck_timer = 0
    waiting_for_schedule = None

    while True:
        logger.info(f"Playing station: {channel_conf['network_name']}")

        if channel_conf["network_type"] in manager.no_schedule:
            schedule_agent.first_play()

        if channel_conf["network_type"] == "guide" and not skip_play:
            logger.info("Starting the guide channel")
            player_state = player.show_guide(channel_conf)
        elif channel_conf["network_type"] == "web" and not skip_play:
            logger.info("Starting the web channel")
            player_state = player.show_web(channel_conf)
        elif channel_conf["network_type"] == "executable" and not skip_play:
            logger.info("Starting an executable channel")
            player.stop_player()
            player_state =  execute_command(channel_conf, input_check)
        elif not skip_play:
            now = datetime.datetime.now()

            week_day = DAYS[now.weekday()]
            hour = now.hour
            skip = now.minute * MIN_1 + now.second

            logger.info(
                f"Starting station {channel_conf['network_name']} at: {week_day} {hour} skipping={skip} "
            )

            player_state = player.play_slot(
                channel_conf["network_name"], datetime.datetime.now()
            )

        logger.debug(f"Got player outcome:{player_state.status}")

        # reset skip
        skip_play = False

        if player_state.status != PlayerState.NO_SCHEDULE:
            waiting_for_schedule = None

        if player_state.status == PlayerState.CHANNEL_CHANGE:
            stuck_timer = 0
            player.parental_unlocked_network = None
            # Close any lingering pop-up overlay
            player._close_now_playing()
            # Cache stations to prevent race conditions during reload
            station_cache = manager.stations
            stations_len = len(station_cache)
            #if we got anything, we'll tune up one channel
            tune_up = True
            # get the json payload
            if player_state.payload:
                try:
                    as_obj = json.loads(player_state.payload)
                    if "command" in as_obj:
                        if as_obj["command"] == "direct":
                            tune_up = False
                            if "channel" in as_obj:
                                logger.debug(
                                    f"Got direct tune command for channel {as_obj['channel']}"
                                )
                                new_index = manager.index_from_channel(
                                    as_obj["channel"]
                                )
                                if new_index is None:
                                    logger.warning(
                                        f"Got direct tune command but could not find station with channel {as_obj['channel']}"
                                    )
                                else:
                                    channel_index = new_index

                            else:
                                logger.critical(
                                    "Got direct tune command, but no channel specified"
                                )
                        elif as_obj["command"] == "up":
                            tune_up = True
                            logger.debug("Got channel up command")
                        elif as_obj["command"] == "down":
                            tune_up = False
                            logger.debug("Got channel down command")
                            found = False
                            while not found:
                                channel_index -= 1
                                
                                if channel_index < 0:
                                    channel_index = stations_len-1
                                if not station_cache[channel_index]["hidden"]:
                                    found = True


                except Exception as e:
                    logger.exception(e)
                    logger.warning(
                        "Got payload on channel change, but JSON convert failed"
                    )

            if tune_up:
                logger.info("Starting channel change")
                found = False
                while not found:
                    channel_index += 1
                    channel_index = channel_index if channel_index < stations_len else 0
                    found = not station_cache[channel_index]["hidden"]

            # save the player state
            ipc.set_state(ipc.KEY_CHANNEL_INDEX, channel_index)
            channel_conf = station_cache[channel_index]
            player.station_config = channel_conf

            # long_change_effect(player, reception)
            transition_fn(player, reception)

        elif player_state.status == PlayerState.PARENTAL_CONTROLS:
            stuck_timer = 0
            player_state = player.prompt_parental_controls(channel_conf)
            if player_state.status != PlayerState.SUCCESS:
                skip_play = True

        elif player_state.status == PlayerState.PLAY_FILE:
            print("Got playfile!", player_state.payload )
            skip_play = True
            player_state = player.play_and_wait(player_state.payload)

        elif player_state.status == PlayerState.RELOAD_STATIONS:
            # The menu (or web console) changed the station files.  Re-read
            # them and keep playing the same channel if it still exists; if it
            # was deleted, retune rather than crash on a missing station.
            current_number = channel_conf["channel_number"]
            try:
                player.reload_stations()
            except Exception as e:
                logger.exception(e)
                logger.error("Station reload failed; keeping the previous station list")
            if not len(manager.stations):
                logger.warning("All stations were removed; waiting on static until one is added")
                reason = _wait_for_first_channel(player, manager, logger)
                if reason is not None:
                    graceful_exit(reason)
                    return 0
                current_number = manager.stations[0]["channel_number"]
            new_index = manager.index_from_channel(current_number)
            if new_index is None:
                logger.warning("Current channel %s no longer exists; tuning to the first station", current_number)
                channel_index = 0
            else:
                channel_index = new_index
            ipc.set_state(ipc.KEY_CHANNEL_INDEX, channel_index)
            channel_conf = manager.stations[channel_index]
            player.station_config = channel_conf
            if new_index is None:
                transition_fn(player, reception)
        elif player_state.status == PlayerState.BREAK_IN:
            skip_play = True
            player_state = player.play_break_in(player_state.payload)

        elif player_state.status == PlayerState.NO_SCHEDULE:
            stuck_timer = 0
            network_name = channel_conf["network_name"]
            if waiting_for_schedule != network_name:
                waiting_for_schedule = network_name
                logger.warning(f"Nothing scheduled on {network_name} - waiting for the schedule agent to build it")
                player.play_file(standby_image_for(channel_conf))
                update_status_socket("stuck", network_name, channel_conf["channel_number"], "Building schedule")
            schedule_agent.request_build(network_name)

            new_state = wait_for_input(1)
            if new_state is not None and player.handle_runtime_command_outcome(new_state):
                new_state = None      # the menu, volume etc.: handled, keep waiting
            player.tick_osd()
            if new_state is not None:
                player_state = new_state
                skip_play = True

        elif player_state.status == PlayerState.FAILED:
            stuck_timer += 1

            # only put it up once after 2 seconds of being stuck
            if stuck_timer == 2:
                player.play_file(standby_image_for(channel_conf))
            current_title_on_stuck = player.get_current_path()
            update_status_socket(
                "stuck",
                channel_conf["network_name"],
                channel_conf["channel_number"],
                current_title_on_stuck,
            )

            time.sleep(1)
            logger.critical(
                "Player failed to start - resting for 1 second and trying again"
            )

            # check for channel change so it doesn't stay stuck on a broken channel
            new_state = input_check()
            if new_state is not None and player.handle_runtime_command_outcome(new_state):
                new_state = None
            player.tick_osd()
            if new_state is not None:
                player_state = new_state
                # set skip play so outcome isn't overwritten
                # and the channel change can be processed next loop
                skip_play = True
        elif player_state.status == PlayerState.SUCCESS:
            stuck_timer = 0
        elif player_state.status == PlayerState.EXIT_COMMAND:
            graceful_exit("exit command")
            return 0
        else:
            stuck_timer = 0


def start_api_server_with_shutdown_queue(shutdown_queue, command_q):
    from fs42.fs42_server import fs42_server

    fs42_server.run_with_shutdown_queue(shutdown_queue, command_q)


def run_player(transition_fn=None, no_server=False):
    """Run the TV player.

    This is the body of what upstream had inline under ``__main__``.  It is a
    function now so the single-executable supervisor can invoke it as a role,
    and so it can return an exit code instead of calling ``exit()``.

    ``no_server`` is the normal case under the supervisor, which runs the API
    as its own supervised child.  Running the player directly (or with
    ``--no_server`` unset) still starts the API as a child process, so
    ``python field_player.py`` behaves as it always has.
    """
    global api_commands_queue

    if transition_fn is None:
        transition_fn = short_change_effect

    # The state bus must exist before anything reads or writes status.
    paths.first_run_seed()
    ipc.init_db()

    shutdown_queue = None
    api_proc = None
    if not no_server:
        shutdown_queue = multiprocessing.Queue()
        api_commands_queue = multiprocessing.Queue()
        api_proc = multiprocessing.Process(
            target=start_api_server_with_shutdown_queue,
            args=(shutdown_queue, api_commands_queue),
            daemon=True,
        )
        api_proc.start()
    else:
        api_commands_queue = None

    schedule_lock = multiprocessing.Lock()

    try:
        main_loop(
            transition_fn,
            shutdown_queue=shutdown_queue,
            api_proc=api_proc,
            schedule_lock=schedule_lock,
        )
    finally:
        if shutdown_queue is not None:
            shutdown_queue.put("shutdown")
        if api_proc is not None:
            api_proc.join(timeout=5)
    return 0


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="FieldStation42 Player")
    parser.add_argument(
        "-t",
        "--transition",
        choices=["long", "short", "none"],
        help="Transition effect to use on channel change",
    )
    parser.add_argument(
        "-l", "--logfile", help="Set logging to use output file - will append each run"
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Set logging verbosity level to very chatty",
    )
    parser.add_argument(
        "--no_server",
        action="store_true",
        help="Do not start the web API server process.",
    )
    return parser.parse_known_args(argv)[0]


def main(argv=None):
    args = _parse_args(argv)

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.logfile:
        formatter = logging.Formatter("%(asctime)s:%(levelname)s:%(name)s:%(message)s")
        fh = logging.FileHandler(args.logfile)
        fh.setFormatter(formatter)
        logging.getLogger().addHandler(fh)

    transitions = {
        "long": long_change_effect,
        "short": short_change_effect,
        "none": none_change_effect,
    }
    trans_fn = transitions.get(args.transition or "short")

    return run_player(transition_fn=trans_fn, no_server=args.no_server)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        multiprocessing.set_start_method("spawn", force=True)
    except RuntimeError:
        pass
    raise SystemExit(main())
