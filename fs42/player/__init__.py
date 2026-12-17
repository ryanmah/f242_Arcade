"""The pieces of the TV player that this fork adds around upstream's
``StationPlayer`` (fs42/station_player.py).

Upstream's player is one large class.  Everything the desktop build bolted on
- starting and watching mpv, hosting the on-screen menu, the picture effects,
keeping the guide process warm, the start-up video - lives here as mixins, so
that file stays close to upstream (cheap merges) and each concern can be read
on its own:

    mpv_host      starting mpv, its options, crash handling, volume, the OSD
    menu_host     the menu process, its frames inside mpv, keys, gamepad
    effects_host  CRT look, tune-in static, scramble and fade effects
    guide_host    the guide channel's process
    intro         the start-up video
    outcome       PlayerState / PlayerOutcome
"""
