import copy
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


LOGGER = logging.getLogger(__name__)

# OrcaSlicer reads filament per slot from Moonraker's lane_data namespace.
# Zmod writes it itself (lane1..laneN) unless HelixScreen manages lane_data
# (save variable helix = 1). Then HelixScreen's entries ("lane1".."lane4" on
# the AD5X, "T0".."T3" on the Creator 5, found by their "lane" field) are
# merged with Zmod's slots: Zmod's slots are what is loaded, so an entry left
# on a different spool (HelixScreen rewrites them from Spoolman when it
# starts) is corrected on the next recheck. No entries are created.
LANE_DATA_NAMESPACE = "lane_data"
LANE_DATA_POLL = 2.0
LANE_DATA_RETRY = 10.0
LANE_DATA_RECHECK = 15.0
# Polls Zmod's slots must read the same before they are written. Right after
# boot the IFS reports every slot empty until its sensors are read.
LANE_DATA_SETTLE_POLLS = 3
# A slot empty for this long has lost its spool, as in zmod_afc (EMPTY_DELAY);
# a shorter gap may be the IFS blinking.
LANE_DATA_EMPTY_DELAY = 30.0
# Set to null in the entry of a slot that lost its spool, as HelixScreen does.
LANE_DATA_EMPTY_KEYS = ("color", "colors", "color_mode", "filament_type")
# Fields that describe one particular spool; dropped from an entry once its
# color, material or AFC lane spool no longer matches.
LANE_DATA_SPOOL_KEYS = (
    "spool_id", "spool_name", "name", "vendor", "vendor_name",
    "helix_spoolman_filament_id", "spoolman_vendor_id",
    "spoolman_filament_id", "helix_spoolman_vendor_id", "helix_filament_id_source",
    "remaining_weight_g", "total_weight_g", "nozzle_temp", "bed_temp",
    "lanetag_uid", "ff_nfc_uid", "zmod_nfc_uid",   # LaneTag for Klipper's (ff_nfc_uid before
    # its 0.12), and zmod_nfc's before it
    "filament_id",
)
# The "writer" HelixScreen puts in the records it owns.
HELIX_WRITER = "helixscreen"
# Marks entries this plugin created; zmod_afclite used its own name.
LANE_DATA_OWNER_KEYS = ("zmod_afcplus", "zmod_afclite")
UNSET_MATERIALS = ("NONE", "N/A", "?", "")

# Zmod's built-in AFC panel (zmod_afc, Zmod 1.7.5+) keeps a lane's Spoolman
# spool in save_variables as afc_spool_lane<N>.
AFC_SPOOL_VARIABLE = "afc_spool_lane"

# Spoolman is reached through Moonraker's [spoolman] proxy.
SPOOLMAN_TIMEOUT = 30.0
# A spool whose color could not be fetched is tried again after this long.
SPOOLMAN_COLOR_RETRY = 60.0
# A fetched spool is fetched again after this long, for edits in Spoolman.
SPOOLMAN_REFRESH = 600.0
# OrcaSlicer's filament id ("OF..."), on the Spoolman filament: the
# lane-status-spec key, from spoolman-lane-sync.
ORCA_FILAMENT_ID_FIELD = "orca_filament_id"


def json_request(url, method, query=None, body=None, timeout=5):
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def bare_hex(value):
    """A color as 6 uppercase hex digits without '#', or "" if it is not one."""
    color = str(value or "").replace("#", "").strip().upper()[:6]
    try:
        int(color, 16)
    except ValueError:
        return ""
    return color if len(color) == 6 else ""


def orca_filament_id(filament):
    """The OrcaSlicer filament id in a Spoolman filament's extra fields, or
    None. Spoolman stores extra values JSON-encoded. Only a string id is
    used: a number is a Spoolman filament id, and a Bambu "GF" code needs
    Orca's translation table, which the printer does not have."""
    raw = ((filament or {}).get("extra") or {}).get(ORCA_FILAMENT_ID_FIELD) or ""
    try:
        decoded = json.loads(raw)
        if isinstance(decoded, str):
            raw = decoded
    except (TypeError, ValueError):
        pass
    value = str(raw).strip()
    if not value or value.isdigit() or value.upper().startswith("GF"):
        return None
    return value


class ZmodSlots:
    """Zmod's slots as zmod_color reports them, the same data the built-in
    AFC panel shows."""

    def __init__(self, printer):
        self.printer = printer
        self.zmod_color = None
        self.save_variables = None
        self.print_stats = None
        # True on Zmod models with one extruder per lane (Creator 5); False on
        # models that feed one extruder from an IFS (AD5X).
        self.toolchanger = False

    def handle_ready(self):
        self.zmod_color = self.printer.lookup_object("zmod_color")
        self.save_variables = self.printer.lookup_object("save_variables", None)
        self.print_stats = self.printer.lookup_object("print_stats", None)
        status = self.zmod_color.get_status(self.printer.get_reactor().monotonic())
        self.toolchanger = int(status.get("total_tools", 1) or 1) > 1

    def variables(self):
        return getattr(self.save_variables, "allVariables", None) or {}

    def printing(self, eventtime):
        if self.print_stats is None:
            return False
        return self.print_stats.get_status(eventtime).get("state") in ("printing", "paused")

    def spool_id(self, zmod_slot):
        try:
            spool_id = int(self.variables().get(f"{AFC_SPOOL_VARIABLE}{zmod_slot}") or 0)
        except (TypeError, ValueError):
            return None
        return spool_id if spool_id > 0 else None

    def read(self, eventtime):
        status = self.zmod_color.get_status(eventtime)
        slots = {}
        for slot in status.get("slots", []):
            try:
                slots[int(slot.get("ID"))] = slot
            except (TypeError, ValueError):
                continue
        # With the stock Flashforge screen enabled ("display"), Zmod only knows
        # the AD5X's IFS slots when it reports filament_known; the Creator 5
        # reads its toolhead sensors either way.
        presence_known = self.toolchanger or not status.get("display")
        if "filament_known" in status:
            presence_known = self.toolchanger or bool(status["filament_known"])
        palette = [c for c in (bare_hex(entry) for entry in status.get("palette") or []) if c]
        return {
            "slot_count": max(1, int(status.get("color_limit", 4) or 4)),
            "slots": slots,
            "presence_known": presence_known,
            "palette": palette,
        }

    def snap(self, color, palette):
        """The palette entry Zmod stores for a color, picked as zmod_afc does
        (CIE76 distance); the Creator 5 keeps only a palette index. Without a
        palette (AD5X) any color is stored as it is."""
        if not palette or color in palette:
            return color
        zmod_color = self.zmod_color

        def lab(value):
            return zmod_color.rgb_to_lab(
                int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))

        target = lab(color)
        return min(palette, key=lambda entry: zmod_color.delta_e76(*target, *lab(entry)))


class LaneDataSync:
    """Mirror Zmod's slot color/material into Moonraker's lane_data namespace.

    The reactor timer only takes a snapshot of Zmod's slots; HTTP runs on a
    worker thread so Klipper never blocks on Moonraker. Entries are rechecked
    every LANE_DATA_RECHECK seconds and written only where they disagree with
    Zmod: an exact spool color from another writer (FF_NFC, SpoolSync,
    HelixScreen) stays while it is the same Zmod color, and an empty slot has
    no material. The built-in AFC panel's lane spool wins over a spool another
    writer left in the entry."""

    def __init__(self, printer, slots, url):
        self.printer = printer
        self.reactor = printer.get_reactor()
        self.slots = slots
        self.url = url.rstrip("/") + "/server/database/item"
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = False
        self._desired = None
        self._palette = []
        self._reading = None
        self._settled = 0
        self._slot_count = 0
        self._empty_since = {}   # zmod slot -> when it started to read empty
        self._timer = None
        # BuiltinAFC.spool_color, when spool_colors is on.
        self.spool_color = None
        # BuiltinAFC.filament_id.
        self.filament_id = None
        printer.register_event_handler("klippy:disconnect", self._handle_disconnect)

    def start(self):
        thread = threading.Thread(target=self._run, name="zmod_afcplus lane_data")
        thread.daemon = True
        thread.start()
        self._timer = self.reactor.register_timer(self._poll, self.reactor.NOW)

    def _handle_disconnect(self):
        # Klipper RESTART builds new objects in the same process; stop this
        # instance's thread so only the new one writes.
        self._stop = True
        self._wake.set()
        if self._timer is not None:
            self.reactor.unregister_timer(self._timer)
            self._timer = None

    def _poll(self, eventtime):
        if self.slots.variables().get("helix", 0) != 1:
            # Zmod writes lane_data itself while HelixScreen does not.
            return eventtime + LANE_DATA_RECHECK
        try:
            snapshot = self.slots.read(eventtime)
            palette = snapshot["palette"]
            desired = {}
            for zmod_slot in range(1, snapshot["slot_count"] + 1):
                slot = snapshot["slots"].get(zmod_slot)
                if slot is None:
                    continue
                material = str(slot.get("Material", "")).upper()
                color = "#" + (bare_hex(slot.get("HEX")) or "FFFFFF")
                spool_id = self.slots.spool_id(zmod_slot)
                # Without presence data a slot counts as loaded.
                loaded = bool(slot.get("hasFilament")) or not snapshot["presence_known"]
                if loaded:
                    self._empty_since.pop(zmod_slot, None)
                    emptied = False
                else:
                    since = self._empty_since.setdefault(zmod_slot, eventtime)
                    # A spool still on the AFC panel's lane is kept until the
                    # panel drops it.
                    emptied = spool_id is None and eventtime - since >= LANE_DATA_EMPTY_DELAY
                desired[f"lane{zmod_slot}"] = {
                    "lane": str(zmod_slot - 1),
                    "color": color,
                    # The lane spool's exact color, for OrcaSlicer, where
                    # Zmod could only store a palette entry close to it.
                    "spool_color": self.spool_color(zmod_slot, spool_id, color, palette) if self.spool_color else None,
                    "material": None if material in UNSET_MATERIALS else material,
                    "loaded": loaded,
                    "emptied": emptied,
                    "spool_id": spool_id,
                    # OrcaSlicer's preset match key, from the Spoolman filament.
                    "filament_id": self.filament_id(spool_id) if self.filament_id and spool_id else None,
                }
            reading = (desired, palette)
            if reading != self._reading:
                self._reading = reading
                self._settled = 1
            elif self._settled < LANE_DATA_SETTLE_POLLS:
                self._settled += 1
            if self._settled < LANE_DATA_SETTLE_POLLS:
                return eventtime + LANE_DATA_POLL
            with self._lock:
                changed = desired != self._desired or palette != self._palette
                self._desired = desired
                self._palette = palette
                self._slot_count = snapshot["slot_count"]
            if changed:
                self._wake.set()
        except Exception:
            LOGGER.exception("Zmod AFC Plus: unable to read slots for lane_data")
        return eventtime + LANE_DATA_POLL

    def _run(self):
        while not self._stop:
            # Woken by a change in Zmod's slots, else a recheck for entries
            # another writer changed.
            self._wake.wait(LANE_DATA_RECHECK)
            self._wake.clear()
            if self._stop:
                break
            with self._lock:
                desired = copy.deepcopy(self._desired)
                palette = list(self._palette)
                slot_count = self._slot_count
            if desired is None:
                continue
            try:
                self._sync(desired, palette, slot_count)
            except Exception as exc:
                LOGGER.warning("Zmod AFC Plus: lane_data sync failed, retrying: %s", exc)
                self._wake.wait(LANE_DATA_RETRY)
                self._wake.set()

    def _request(self, method, query=None, body=None):
        return json_request(self.url, method, query, body)

    @staticmethod
    def _target_key(current, key, lane):
        """The entry holding this lane under another key (HelixScreen's T0..T3
        on the Creator 5), else our laneN key."""
        others = sorted(k for k, v in current.items()
                        if k != key and isinstance(v, dict) and str(v.get("lane")) == lane)
        return others[0] if others else key

    @staticmethod
    def _owned(entry):
        return isinstance(entry, dict) and any(entry.get(k) for k in LANE_DATA_OWNER_KEYS)

    def _same_zmod_color(self, color, zmod_color, palette):
        """True when Zmod would store `color` as `zmod_color`: equal, or the
        same entry of the Creator 5's palette, so a spool's exact color is
        kept rather than replaced by Zmod's approximation."""
        color, zmod_color = bare_hex(color), bare_hex(zmod_color)
        if color == zmod_color:
            return True
        if not palette or not color:
            return False
        return self.slots.snap(color, palette) == zmod_color

    def _lane_value(self, existing, zmod, palette):
        """The entry to store for one lane, starting from what is there."""
        value = copy.deepcopy(existing)
        value["lane"] = zmod["lane"]
        value.pop("zmod_afclite_color", None)  # from old zmod_afclite versions
        if not zmod["loaded"]:
            # OrcaSlicer reads a lane without material as no filament. The
            # rest stays at first, so a slot that only read empty for a
            # moment keeps its spool.
            value["material"] = ""
            if zmod.get("emptied"):
                for key in LANE_DATA_SPOOL_KEYS + LANE_DATA_EMPTY_KEYS:
                    if value.get(key) is not None:
                        value[key] = None
                # A color locked to that spool must not hold the next one off.
                value.pop("helix_locked_color", None)
                value.pop("helix_locked_material", None)
            return value

        same_spool = True
        if not value.get("helix_locked_color"):
            if not self._same_zmod_color(value.get("color"), zmod["color"], palette):
                value["color"] = zmod["color"]
                same_spool = False
            # HelixScreen 1.2 signs its records and sets their color to Zmod's
            # own at every read. Writing the exact one there would only be
            # undone, over and over, and makes HelixScreen drop its own saves.
            signed = value.get("writer") == HELIX_WRITER
            spool_color = None if signed else zmod.get("spool_color")
            if spool_color and bare_hex(value.get("color")) != spool_color:
                value["color"] = f"#{spool_color}"
        if zmod["material"] is not None and not value.get("helix_locked_material"):
            material = str(value.get("material") or "").upper()
            if material != zmod["material"]:
                value["material"] = zmod["material"]
                # An empty material is the slot reading empty, not another spool.
                same_spool = same_spool and not material
        # A spool assigned on the AFC panel is the lane's spool; one another
        # writer left in the entry is stale.
        spool_id = zmod["spool_id"]
        if spool_id is not None and value.get("spool_id") not in (None, spool_id):
            same_spool = False
        if not same_spool:
            for key in LANE_DATA_SPOOL_KEYS:
                value.pop(key, None)
        if spool_id is not None and "spool_id" not in value:
            value["spool_id"] = spool_id
        if zmod.get("filament_id"):
            # The tracker wins over an id another writer took from elsewhere.
            value["filament_id"] = zmod["filament_id"]
        return value

    def _read_entry(self, key):
        """One lane's entry as it is now, or None if it is gone."""
        try:
            reply = self._request("GET", {"namespace": LANE_DATA_NAMESPACE, "key": key})
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            return None
        entry = reply.get("result", {}).get("value")
        return entry if isinstance(entry, dict) else None

    def _sync(self, desired, palette, slot_count):
        try:
            current = self._request("GET", {"namespace": LANE_DATA_NAMESPACE})
            current = current.get("result", {}).get("value") or {}
        except urllib.error.HTTPError as exc:
            if exc.code != 404:  # 404: the namespace does not exist yet
                raise
            current = {}

        for key, zmod in desired.items():
            target = self._target_key(current, key, zmod["lane"])
            if target != key and self._owned(current.get(key)):
                # A duplicate made before the lane's other entry existed.
                self._request("DELETE", {"namespace": LANE_DATA_NAMESPACE, "key": key})
            existing = current.get(target)
            if not isinstance(existing, dict):
                continue    # HelixScreen creates the lane's entry
            if self._lane_value(existing, zmod, palette) == existing:
                continue
            # HelixScreen may have written the entry since the namespace was
            # read (it clears a lane at about the same time), and a write
            # replaces the whole entry: start from the entry as it is now.
            existing = self._read_entry(target)
            if existing is None:
                continue
            value = self._lane_value(existing, zmod, palette)
            if value != existing:
                self._request("POST", body={
                    "namespace": LANE_DATA_NAMESPACE, "key": target, "value": value,
                })

        # Entries earlier versions created for slots that no longer exist (an
        # IFS Jacker unit was removed); never other writers' lanes.
        for key, existing in current.items():
            if not self._owned(existing):
                continue
            try:
                slot = int(key[len("lane"):]) if key.startswith("lane") else 0
            except ValueError:
                continue
            if slot > slot_count:
                self._request("DELETE", {"namespace": LANE_DATA_NAMESPACE, "key": key})


class BuiltinAFC:
    """Additions to the lanes of Zmod's built-in AFC panel (zmod_afc).

    zmod_afc has no hooks, so its lane status is wrapped once it is ready.
    Anything it does not have as expected leaves the panel untouched."""

    def __init__(self, printer, slots, moonraker_url, config):
        self.printer = printer
        self.slots = slots
        self.proxy_url = moonraker_url.rstrip("/") + "/server/spoolman/proxy"
        self.idle_map = config.getboolean("toolchanger_idle_map", True)
        self.spool_colors = config.getboolean("spool_colors", True)
        self.afc = None
        self._lane_status = None
        # Spoolman color ("RRGGBB" or None) and OrcaSlicer filament id per
        # spool ID, when each spool was fetched, and when a fetch is running
        # or last failed.
        self._colors = {}
        self._filament_ids = {}
        self._fetched = {}
        self._fetching = set()
        self._failed = {}
        self._warned = False

    def attach(self):
        afc = self.printer.lookup_object("zmod_afc", None)
        if afc is None or not getattr(afc, "enabled", False):
            LOGGER.info("Zmod AFC Plus: Zmod's AFC panel is off; lane_data only")
            return
        if not callable(getattr(afc, "_lane_status", None)):
            LOGGER.warning("Zmod AFC Plus: unknown zmod_afc version; AFC panel left as it is")
            return
        if not hasattr(afc, "empty_since") or not hasattr(afc, "idle_load"):
            # Lane spools lost at reboot, no head sensor reset after a load.
            LOGGER.warning("Zmod AFC Plus: this Zmod's AFC panel is older than 1.7 of 2026-11-08; update Zmod")
        self.afc = afc
        if hasattr(afc, "idle_map"):
            # Zmod resets file.json to one lane per tool when a print ends.
            self.idle_map = False
        if self.idle_map or self.spool_colors:
            self._lane_status = afc._lane_status
            # zmod_afc's AFC_lane objects call self._lane_status on every query.
            afc._lane_status = self._wrapped_lane_status

    def _wrapped_lane_status(self, eventtime, zmod_slot):
        status = self._lane_status(eventtime, zmod_slot)
        try:
            if self.idle_map and self.slots.toolchanger:
                status["map"] = self._tool_map(eventtime, zmod_slot, status.get("map"))
            if self.spool_colors:
                color = self._spool_color(zmod_slot, status.get("color"))
                if color:
                    status["color"] = color
        except Exception:
            if not self._warned:
                self._warned = True
                LOGGER.exception("Zmod AFC Plus: lane status addition failed")
        return status

    def _tool_map(self, eventtime, zmod_slot, mapped):
        """On a toolchanger each lane is its own toolhead between prints:
        file.json outlives the print that wrote it. During a print a lane the
        mapping leaves out still serves its own toolhead, unless that tool is
        mapped to another lane."""
        own_tool = f"T{zmod_slot - 1}"
        if not self.slots.printing(eventtime):
            return [own_tool]
        if mapped:
            return mapped
        tool_map = getattr(self.afc, "map", None) or []
        return [] if zmod_slot - 1 < len(tool_map) else [own_tool]

    def _spool_color(self, zmod_slot, color):
        spool_id = (getattr(self.afc, "spools", None) or {}).get(zmod_slot)
        palette = [c for c in (bare_hex(e) for e in getattr(self.afc, "palette", None) or []) if c]
        spool_color = self.spool_color(zmod_slot, spool_id, color, palette)
        return f"#{spool_color}" if spool_color else None

    def spool_color(self, zmod_slot, spool_id, color, palette):
        """The spool's own Spoolman color ("RRGGBB") while Zmod stores it as
        the slot's color (on the Creator 5, the same palette entry), else
        None. Zmod versions whose zmod_afc keeps it are asked; otherwise the
        first call for a spool starts fetching its color."""
        slot_color = bare_hex(color)
        if not spool_id or not slot_color:
            return None
        if callable(getattr(self.afc, "spool_color", None)):
            return bare_hex(self.afc.spool_color(zmod_slot, slot_color)) or None
        if spool_id not in self._colors:
            self._fetch_spool(spool_id)
            return None
        self._refresh(spool_id)
        spool_color = self._colors[spool_id]
        if spool_color and self.slots.snap(spool_color, palette) == slot_color:
            return spool_color
        return None

    def filament_id(self, spool_id):
        """The spool's OrcaSlicer filament id, or None; the first call for a
        spool starts fetching it."""
        if not spool_id:
            return None
        if spool_id not in self._fetched:
            self._fetch_spool(spool_id)
            return None
        self._refresh(spool_id)
        return self._filament_ids.get(spool_id)

    def _refresh(self, spool_id):
        if time.monotonic() - self._fetched.get(spool_id, 0) >= SPOOLMAN_REFRESH:
            self._fetch_spool(spool_id)

    def _fetch_spool(self, spool_id):
        now = time.monotonic()
        if spool_id in self._fetching or now - self._failed.get(spool_id, -SPOOLMAN_COLOR_RETRY) < SPOOLMAN_COLOR_RETRY:
            return
        self._fetching.add(spool_id)

        def run():
            try:
                reply = json_request(self.proxy_url, "POST", body={
                    "request_method": "GET", "path": f"/v1/spool/{spool_id}",
                    "use_v2_response": True,
                }, timeout=SPOOLMAN_TIMEOUT)
                filament = ((reply.get("result") or {}).get("response") or {}).get("filament") or {}
                colors = [filament.get("color_hex")]
                colors += str(filament.get("multi_color_hexes") or "").split(",")
                self._colors[spool_id] = next((c for c in map(bare_hex, colors) if c), None)
                self._filament_ids[spool_id] = orca_filament_id(filament)
                self._fetched[spool_id] = time.monotonic()
                self._failed.pop(spool_id, None)
            except Exception as exc:
                self._failed[spool_id] = time.monotonic()
                LOGGER.info("Zmod AFC Plus: spool %d not read from Spoolman: %s", spool_id, exc)
            finally:
                self._fetching.discard(spool_id)

        thread = threading.Thread(target=run, name="zmod_afcplus spoolman")
        thread.daemon = True
        thread.start()


class ZmodAFCPlus:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.slots = ZmodSlots(self.printer)
        moonraker_url = config.get("moonraker_url", "http://127.0.0.1:7125")
        self.lane_data = None
        if config.getboolean("lane_data", True):
            self.lane_data = LaneDataSync(self.printer, self.slots, moonraker_url)
        self.builtin = BuiltinAFC(self.printer, self.slots, moonraker_url, config)
        if self.lane_data is not None and self.builtin.spool_colors:
            self.lane_data.spool_color = self.builtin.spool_color
        if self.lane_data is not None:
            self.lane_data.filament_id = self.builtin.filament_id
        self.printer.register_event_handler("klippy:ready", self._handle_ready)

    def _handle_ready(self):
        if self.printer.lookup_object("zmod_afclite", None) is not None:
            LOGGER.warning(
                "Zmod AFC Plus: zmod_afclite is still loaded and does all of "
                "this itself; remove it (Zmod 1.7.5+ has its own AFC panel)")
            return
        self.slots.handle_ready()
        if self.lane_data is not None:
            self.lane_data.start()
        # After every klippy:ready handler, so zmod_afc has read its settings.
        self.printer.get_reactor().register_callback(lambda e: self.builtin.attach())

    def get_status(self, eventtime=None):
        return {
            "lane_data": self.lane_data is not None,
            "afc_panel": self.builtin.afc is not None,
        }


def load_config(config):
    return ZmodAFCPlus(config)
