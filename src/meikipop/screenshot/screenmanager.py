# meikipop/screenshot/screenmanager.py
import logging
import threading
import time

from PIL import Image

from meikipop.config.config import config, IS_WAYLAND
from meikipop.gui.magpie_manager import magpie_manager
from meikipop.gui.region_selector import RegionSelector

if IS_WAYLAND:
    from . import wayland_mss_shim

    mss = wayland_mss_shim.MSSModuleShim()
else:
    import mss

logger = logging.getLogger(__name__)  # Get the logger


# todo doesnt work when monitors change
class ScreenManager(threading.Thread):
    def __init__(self, shared_state, input_loop):
        super().__init__(daemon=True, name="ScreenManager")
        self.shared_state = shared_state
        self.monitor = None
        self.follow_mouse = False
        self.last_ocr_put_time = 0.0
        self.last_screenshot = None
        self.last_mouse_pos = None
        self.input_loop = input_loop
        if config.scan_region == "region":
            self.set_scan_region()
        elif config.scan_region == "mouse":
            self.set_scan_follow_mouse()
        else:
            try:
                screen_idx = int(config.scan_region)
                self.set_scan_screen(screen_idx)
            except (ValueError, IndexError):
                logger.warning(f"Invalid screen '{config.scan_region}' in config, defaulting to screen 1.")
                self.set_scan_screen(1)

    def run(self):
        logger.debug("Screenshot thread started.")
        while self.shared_state.running:
            try:
                if config.auto_scan_mode and not config.is_enabled:
                    logger.debug(f"paused while auto mode")
                    self._sleep_and_handle_loop_exit(1)
                    continue
                self.shared_state.screenshot_trigger_event.wait()
                self.shared_state.screenshot_trigger_event.clear()
                if not self.shared_state.running: break
                logger.debug("Screenshot: Triggered!")

                # prevent multiple ocr runs during auto_scan_interval_seconds
                seconds_since_last_ocr = time.perf_counter() - self.last_ocr_put_time
                if config.auto_scan_mode and seconds_since_last_ocr < config.auto_scan_interval_seconds:
                    logger.debug(
                        f"...{seconds_since_last_ocr:.2f}s since last ocr, sleeping for another {config.auto_scan_interval_seconds - seconds_since_last_ocr:.2f}s")
                    self._sleep_and_handle_loop_exit(config.auto_scan_interval_seconds - seconds_since_last_ocr)
                    continue

                # prevent ocr runs without mouse movements for auto-on-mouse-move mode
                if config.auto_scan_mode and config.auto_scan_on_mouse_move and self.last_mouse_pos == self.input_loop.get_mouse_pos():
                    continue
                self.last_mouse_pos = self.input_loop.get_mouse_pos()

                logger.debug("screenmanager acquiring lock...")
                with self.shared_state.screen_lock:
                    logger.debug("...successfully acquired lock by screenmanager")
                    start_time = time.perf_counter()
                    screenshot, geometry = self.take_screenshot()
                logger.debug("...successfully released lock by screenmanager")
                processing_duration = time.perf_counter() - start_time
                logger.debug(f"Screenshot {screenshot.size} complete in {processing_duration:.2f}s")

                if self.last_screenshot and self.last_screenshot.raw == screenshot.raw:
                    logger.debug(f"Screen content didnt change... skipping ocr")
                    self._sleep_and_handle_loop_exit(0.1)
                    continue

                self.last_screenshot = screenshot
                self.last_mouse_pos = self.input_loop.get_mouse_pos()
                img = Image.frombytes("RGB", screenshot.size, screenshot.bgra, "raw", "BGRX")
                self.shared_state.ocr_queue.put((img, geometry))
                self.last_ocr_put_time = time.perf_counter()
            except:
                logger.exception("An unexpected error occurred in the screenshot loop. Continuing...")
                self._sleep_and_handle_loop_exit(1)
        logger.debug("Screenshot thread stopped.")

    def take_screenshot(self):
        # returns the screenshot together with the geometry it was taken from, so hit scans of the
        # resulting ocr stay correct even if the scan area changes (e.g. follow-mouse) in the meantime
        with mss.mss() as sct:
            if self.follow_mouse:
                monitor = self._get_monitor_under_mouse(sct.monitors)
                if monitor != self.monitor:
                    logger.debug(f"Mouse moved to screen {monitor}")
                self.monitor = monitor
            monitor = self.monitor
            sct_img = sct.grab(monitor)
            return sct_img, (monitor["left"], monitor["top"], monitor["width"], monitor["height"])

    def _get_monitor_under_mouse(self, monitors):
        # same coordinate space as the hit scan
        x, y = magpie_manager.transform_raw_to_visual(self.input_loop.get_mouse_pos(), 1)
        screens = monitors[1:] or monitors  # monitors[0] is the combined virtual screen

        def distance_sq(m):  # 0 if the mouse is on this screen
            dx = max(m["left"] - x, 0, x - (m["left"] + m["width"] - 1))
            dy = max(m["top"] - y, 0, y - (m["top"] + m["height"] - 1))
            return dx * dx + dy * dy

        return min(screens, key=distance_sq)

    def set_scan_follow_mouse(self):
        logger.info("Set scan area to the screen under the mouse")
        self.follow_mouse = True
        with mss.mss() as sct:
            self.monitor = self._get_monitor_under_mouse(sct.monitors)

    def set_scan_region(self):
        scan_rect = RegionSelector.get_region()
        if scan_rect:
            self.follow_mouse = False
            logger.info(f"Set scan area to region {scan_rect}")
            self.monitor = {"top": scan_rect.y(), "left": scan_rect.x(), "width": scan_rect.width(),
                            "height": scan_rect.height()}
            return True
        else:
            logger.info("Region selection cancelled.")
            return False

    def set_scan_screen(self, screen_index):
        logger.info(f"Set scan area to screen {screen_index}")
        with mss.mss() as sct:
            if screen_index < len(sct.monitors):
                self.follow_mouse = False
                self.monitor = sct.monitors[screen_index]
            else:
                logger.error(f"Cannot set scan screen: index {screen_index} is out of bounds.")

    def force_screenshot_trigger(self):
        self.last_screenshot = None
        self.last_mouse_pos = None

    def _sleep_and_handle_loop_exit(self, interval):
        if config.auto_scan_mode:
            time.sleep(interval)
            self.shared_state.screenshot_trigger_event.set()
        else:
            self.shared_state.hit_scan_queue.trigger()

    @staticmethod
    def get_screens():
        with mss.mss() as sct:
            return sct.monitors