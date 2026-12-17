"""The guide channel's process (tkinter), kept warm between tune-ins."""

import multiprocessing

from fs42.station_manager import StationManager


def _guide_channel_runner():
    from fs42.guide_tk import guide_channel_runner

    return guide_channel_runner

def _guide_commands():
    from fs42.guide_tk import GuideCommands

    return GuideCommands


class GuideHostMixin:
    def _guide_alive(self):
        return self.guide_process is not None and self.guide_process.is_alive()

    def _start_guide_process(self, guide_config, hidden):
        self.guide_queue = multiprocessing.Queue()
        self.guide_process = multiprocessing.Process(
            target=_guide_channel_runner(),
            args=(guide_config, self.guide_queue, hidden),
            name="fs42-guide",
        )
        self.guide_process.daemon = True
        self.guide_process.start()

    def warm_guide(self):
        """Start the guide process hidden so tuning to it later is quick."""
        if self._guide_alive():
            return
        guide_config = StationManager().guide_config
        if not guide_config or guide_config.get("network_type") != "guide":
            return
        try:
            self._start_guide_process(guide_config, hidden=True)
            self._l.info("Guide channel process started in the background")
        except Exception as e:
            self._l.warning("Could not pre-start the guide channel: %s", e)

    def _stop_guide_process(self):
        if self.guide_process is None:
            return
        try:
            if self.guide_queue is not None and self.guide_process.is_alive():
                self.guide_queue.put(_guide_commands().exit_process)
                self.guide_process.join(timeout=2)
        except Exception:
            pass
        try:
            if self.guide_process.is_alive():
                self.guide_process.terminate()
                self.guide_process.join(timeout=1)
        except Exception:
            pass
        self.guide_process = None
        self.guide_queue = None
