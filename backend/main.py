import asyncio
import json
import fastf1
import numpy as np
import os
import gc
import traceback
import websockets
import pandas as pd
import time
import aiohttp
import zlib
import base64
import warnings
from urllib.parse import quote
from fastapi import FastAPI, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import uvicorn
import datetime
import copy
import logging
import tempfile
import threading
import unicodedata
import urllib.parse
import requests
from signalrcore.hub_connection_builder import HubConnectionBuilder

# Suppress FastF1 deprecation warnings to keep logs clean
warnings.simplefilter(action='ignore', category=FutureWarning)

app = FastAPI()

# Mount the F1_Frames directory for the landing page
app.mount("/F1_Frames", StaticFiles(directory="F1_Frames"), name="frames")

# Mount shared Brown GP brand assets
app.mount("/assets", StaticFiles(directory="../assets"), name="assets")

# LANDING-002: separate mobile WebP assets; legacy /F1_Frames remains untouched.
app.mount("/F1_Webp_LANDING002", StaticFiles(directory="F1_Webp_LANDING002"), name="landing002_frames")

app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

if not os.path.exists('f1cache'): os.makedirs('f1cache')
if not os.path.exists('replay_cache'): os.makedirs('replay_cache')

fastf1.Cache.enable_cache('f1cache')

TRACK_MAP_CACHE = {}

def _get_track_map(event: str, year: int) -> dict:
    cache_key = f"{year}_{event}"
    if cache_key in TRACK_MAP_CACHE:
        return TRACK_MAP_CACHE[cache_key]

    # An upcoming race has no current-year telemetry yet, so try recent editions.
    for event_year in range(year, max(year - 4, 2020), -1):
        try:
            session = fastf1.get_session(event_year, event, 'R')
            session.load(telemetry=True, laps=True, weather=False, messages=False)
            fastest_lap = session.laps.pick_fastest()
            telemetry = fastest_lap.get_telemetry()[['X', 'Y']].dropna()
            if telemetry.empty:
                continue
            stride = max(1, len(telemetry) // 360)
            points = [[round(float(row.X), 1), round(float(row.Y), 1)]
                      for _, row in telemetry.iloc[::stride].iterrows()]
            result = {"points": points, "source_year": event_year}
            TRACK_MAP_CACHE[cache_key] = result
            return result
        except Exception:
            continue

    return {"points": [], "source_year": None}

def empty_live_data():
    return {
        "SessionInfo": {}, "TimingData": {}, "TimingAppData": {},
        "Position": {}, "RaceControlMessages": {"Messages": []}, "DriverList": {},
        "SessionData": {}, "ExtrapolatedClock": {}, "LapCount": {}, "TrackStatus": {},
        "TimingStats": {}, "TopThree": {}, "WeatherData": {}, "Heartbeat": {}, "RcmSeries": {},
    }

LIVE_DATA = empty_live_data()

ALL_RACES = [
    (2026, "Japan"), (2026, "China"), (2026, "Australia"),
    (2025, "Abu Dhabi"), (2025, "Qatar"), (2025, "Las Vegas"), (2025, "Brazil"), (2025, "Mexico"),
    (2025, "United States"), (2025, "Singapore"), (2025, "Azerbaijan"), (2025, "Italy"), (2025, "Netherlands"), 
    (2025, "Hungary"), (2025, "Belgium"), (2025, "Great Britain"), (2025, "Austria"), (2025, "Canada"), 
    (2025, "Spain"), (2025, "Monaco"), (2025, "Emilia Romagna"), (2025, "Miami"), (2025, "Saudi Arabia"), 
    (2025, "Bahrain"), (2025, "Japan"), (2025, "China"), (2025, "Australia"),
    (2024, "Abu Dhabi"), (2024, "Qatar"), (2024, "Las Vegas"), (2024, "Brazil"), (2024, "Mexico"),
    (2024, "United States"), (2024, "Singapore"), (2024, "Azerbaijan"), (2024, "Italy"), (2024, "Netherlands"), 
    (2024, "Belgium"), (2024, "Hungary"), (2024, "Great Britain"), (2024, "Austria"), (2024, "Spain"), 
    (2024, "Canada"), (2024, "Monaco"), (2024, "Emilia Romagna"), (2024, "Miami"), (2024, "China"), 
    (2024, "Japan"), (2024, "Australia"), (2024, "Saudi Arabia"), (2024, "Bahrain")
]

CACHE_VERSION = 6
COMPUTE_CHUNK_SIZE = 300
RACES_PER_DAY = 4
PRECOMPUTE_INTERVAL_HOURS = 6
CACHE_STATUS = {}

def deep_update(mapping, update_dict):
    for k, v in update_dict.items():
        if isinstance(v, dict) and k in mapping and isinstance(mapping[k], dict):
            deep_update(mapping[k], v)
        else:
            mapping[k] = v
    return mapping

# Lifecycle state is owned by the asyncio event loop, not callback threads.
SESSION_STATE_FILE = os.path.expanduser("~/.config/brown-gp/session_state.json")
STATUSES = {"Inactive", "Started", "Aborted", "Finished", "Finalised"}
live_lock = asyncio.Lock()
recap_refresh = asyncio.Event()
recap_cache = {}
last_persisted_state = None
upstream_connected = False
upstream_subscribed = False

def fresh_lifecycle():
    return dict(status=None, has_started=False, status_time=None, status_index=-1,
                series_index=-1, qualifying_part=None, identity_time=None,
                retired_keys=[], completed_info={}, recap_target={},
                genuine_roster=False, synchronized=False)

LIFECYCLE = fresh_lifecycle()

def utc_stamp(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except (ValueError, OSError, OverflowError):
        return None

def session_start(info):
    try:
        dt = datetime.datetime.fromisoformat(info["StartDate"].replace("Z", "+00:00"))
        if dt.tzinfo is None:
            offset = info["GmtOffset"]
            sign = -1 if offset.startswith("-") else 1
            parts = offset.lstrip("+-").split(":")
            delta = datetime.timedelta(hours=int(parts[0]), minutes=int(parts[1]),
                                       seconds=int(parts[2]) if len(parts) > 2 else 0)
            dt = dt.replace(tzinfo=datetime.timezone(sign * delta))
        return dt.timestamp()
    except (KeyError, AttributeError, TypeError, ValueError, IndexError, OSError, OverflowError):
        return None

def session_key(info):
    key = info.get("Key") if isinstance(info, dict) else None
    return str(key) if isinstance(key, (int, str)) and str(key) else None

def meeting(info):
    value = info.get("Meeting")
    return value if isinstance(value, dict) else {}

def session_label(value):
    if not isinstance(value, str):
        return ""
    value = unicodedata.normalize("NFKD", value.casefold())
    value = " ".join("".join(c for c in value if not unicodedata.combining(c)).split())
    return {"sprint shootout": "sprint qualifying", "sq": "sprint qualifying"}.get(value, value)

def recap_has_results(value):
    if not isinstance(value, dict) or not value.get("is_recap"):
        return False
    if value.get("recap_mode") == "off_week":
        return bool(value.get("race"))
    return value.get("recap_mode") == "mid_weekend" and bool(value.get("results"))

def recap_matches(value, info):
    if not recap_has_results(value) or not session_key(info):
        return False
    if value.get("session_key") is not None and str(value["session_key"]) != session_key(info):
        return False
    event, name = session_label(meeting(info).get("Name")), session_label(info.get("Name"))
    start, generated = session_start(info), utc_stamp(value.get("timestamp"))
    if not event or not name or start is None or generated is None or generated < start:
        return False
    year = str(info.get("StartDate", ""))[:4]
    recap_year = str(value.get("season") or str(value.get("timestamp", ""))[:4])
    return (year == recap_year and event == session_label(value.get("event_name"))
            and name == session_label(value.get("last_session")))

def selected_recap():
    if not recap_has_results(recap_cache):
        return None
    target = LIFECYCLE["recap_target"]
    if target:
        return recap_cache if recap_matches(recap_cache, target) else None
    info = LIVE_DATA["SessionInfo"]
    if not session_key(info):
        return recap_cache
    start = session_start(info)
    previous = utc_stamp(recap_cache.get("session_date_utc") or recap_cache.get("timestamp"))
    same = (session_label(recap_cache.get("event_name")) == session_label(meeting(info).get("Name"))
            and session_label(recap_cache.get("last_session")) == session_label(info.get("Name")))
    if start is not None and previous is not None and previous < start and not same:
        return recap_cache
    return None

def display_mode():
    if LIFECYCLE["status"] != "Finalised" and LIFECYCLE["has_started"]:
        return "live" if LIFECYCLE["synchronized"] else "waiting"
    if LIFECYCLE["status"] in ("Aborted", "Finished"):
        return "waiting"
    return "recap" if selected_recap() is not None else "waiting"

def session_view():
    info = dict(LIVE_DATA["SessionInfo"])
    mode = display_mode()
    info.update(BrownGPMode=mode, RecapData=selected_recap() if mode == "recap" else None,
                BrownGPLifecycleStatus=LIFECYCLE["status"],
                BrownGPQualifyingPart=LIFECYCLE["qualifying_part"],
                BrownGPSynchronized=LIFECYCLE["synchronized"],
                BrownGPUpstreamConnected=upstream_connected,
                BrownGPSubscriptionRequested=upstream_subscribed)
    return info

def read_recap_cache():
    try:
        with open("recap_cache.json", encoding="utf-8") as f:
            value = json.load(f)
        return value if recap_has_results(value) else {}
    except (OSError, ValueError, TypeError):
        return {}

def atomic_json(path, value):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".brown-gp-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

def persist_session():
    global last_persisted_state
    if not session_key(LIVE_DATA["SessionInfo"]):
        return
    try:
        value = {
            "version": 1, "session_info": LIVE_DATA["SessionInfo"],
            "driver_list": LIVE_DATA["DriverList"] if LIFECYCLE["genuine_roster"] else {},
            "lifecycle": {k: v for k, v in LIFECYCLE.items() if k != "synchronized"},
        }
        serialized = json.dumps(value, separators=(",", ":"))
        if serialized != last_persisted_state:
            atomic_json(SESSION_STATE_FILE, value)
            last_persisted_state = serialized
    except (OSError, ValueError, TypeError):
        print("[SESSION] Could not persist session metadata")

def restore_session():
    try:
        with open(SESSION_STATE_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        info, drivers, life = saved["session_info"], saved["driver_list"], saved["lifecycle"]
        if saved["version"] != 1 or not session_key(info) or not isinstance(drivers, dict) or not isinstance(life, dict):
            raise ValueError("state shape")
        restored = fresh_lifecycle()
        restored.update({k: life[k] for k in restored if k in life and k != "synchronized"})
        if (restored["status"] not in STATUSES | {None}
            or any(type(restored[k]) is not bool for k in ("has_started", "genuine_roster"))
            or any(type(restored[k]) is not int for k in ("status_index", "series_index"))
            or any(restored[k] is not None and type(restored[k]) not in (int, float)
                   for k in ("status_time", "identity_time"))
            or not isinstance(restored["retired_keys"], list)
            or not all(isinstance(k, str) for k in restored["retired_keys"])
            or any(not isinstance(restored[k], dict) for k in ("completed_info", "recap_target"))):
            raise ValueError("state fields")
        LIVE_DATA["SessionInfo"] = info
        LIVE_DATA["DriverList"] = drivers if restored["genuine_roster"] else {}
        LIFECYCLE.update(restored)
        # A metadata-only restart is NOT a synchronized timing table.
        print("[SESSION] Restored metadata; timing synchronization not assumed")
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print("[SESSION] Ignoring unreadable session metadata cache")

def begin_session(info, stamp):
    old = LIVE_DATA["SessionInfo"]
    completed, target = LIFECYCLE["completed_info"], LIFECYCLE["recap_target"]
    retired = list(LIFECYCLE["retired_keys"])
    if session_key(old):
        retired.append(session_key(old))
        # A genuinely new key supersedes an old active session even if the
        # Finalised event was missed; never manufacture a Finalised status.
        if LIFECYCLE["has_started"]:
            target = copy.deepcopy(old)
    LIVE_DATA.clear()
    LIVE_DATA.update(empty_live_data())
    LIFECYCLE.clear()
    LIFECYCLE.update(fresh_lifecycle())
    LIFECYCLE.update(completed_info=completed, recap_target=target,
                     retired_keys=retired[-64:], identity_time=stamp)
    LIVE_DATA["SessionInfo"] = copy.deepcopy(info)
    recap_refresh.set()

def accept_status(status, stamp, index=None):
    if not isinstance(status, str) or status not in STATUSES:
        return False
    if index is not None:
        if index <= LIFECYCLE["status_index"]:
            return False
        LIFECYCLE["status_index"] = index
    old_stamp = LIFECYCLE["status_time"]
    if stamp is not None and old_stamp is not None and stamp < old_stamp:
        # A historical Started entry can prove that an Inactive session
        # has already run, but must not replace its newer status.
        if index is not None and status == "Started":
            LIFECYCLE["has_started"] = True
        return False
    if LIFECYCLE["status"] == "Finalised" and status != "Finalised":
        return False
    changed = LIFECYCLE["status"] != status
    LIFECYCLE["status"] = status
    if stamp is not None:
        LIFECYCLE["status_time"] = stamp
    if status == "Started":
        LIFECYCLE["has_started"] = True
    if status == "Finalised":
        LIFECYCLE["completed_info"] = copy.deepcopy(LIVE_DATA["SessionInfo"])
        LIFECYCLE["recap_target"] = copy.deepcopy(LIVE_DATA["SessionInfo"])
        if changed:
            recap_refresh.set()
    return True

def series_entries(value):
    if isinstance(value, list):
        return list(enumerate(value))
    if isinstance(value, dict):
        return sorted((int(k), v) for k, v in value.items() if str(k).isdigit())
    return []

def entry_stamp(entry):
    for field in ("Utc", "Timestamp", "Time"):
        stamp = utc_stamp(entry.get(field))
        if stamp is not None:
            return stamp
    return None

def apply_session_info(content, stamp):
    if not isinstance(content, dict):
        return False, False
    old = LIVE_DATA["SessionInfo"]
    key, old_key = session_key(content), session_key(old)
    new = bool(key and key != old_key)
    if new:
        if key in LIFECYCLE["retired_keys"]:
            return False, False
        a, b = session_start(old), session_start(content)
        if a is not None and b is not None and b < a:
            return False, False
        if stamp is not None and LIFECYCLE["identity_time"] is not None and stamp < LIFECYCLE["identity_time"]:
            return False, False
        begin_session(content, stamp)
    elif not old_key:
        return False, False
    elif not key and meeting(old).get("Key") is not None and meeting(content).get("Key") is not None:
        if meeting(old)["Key"] != meeting(content)["Key"]:
            return False, False
    patch = copy.deepcopy(content)
    status = patch.pop("SessionStatus", None)
    if not new:
        deep_update(LIVE_DATA["SessionInfo"], patch)
    if isinstance(status, str) and status in STATUSES:
        if accept_status(status, stamp):
            LIVE_DATA["SessionInfo"]["SessionStatus"] = status
    elif status is not None:
        LIVE_DATA["SessionInfo"]["SessionStatus"] = status
    if LIFECYCLE["status"] == "Finalised":
        LIFECYCLE["completed_info"] = copy.deepcopy(LIVE_DATA["SessionInfo"])
        LIFECYCLE["recap_target"] = copy.deepcopy(LIVE_DATA["SessionInfo"])
    start = session_start(LIVE_DATA["SessionInfo"])
    # An inactive state encountered midway through a cold join could be a
    # suspension. Require evidence that collection began before the start.
    if (not LIFECYCLE["has_started"] and LIFECYCLE["status"] in (None, "Inactive")
        and start is not None and stamp is not None and stamp <= start):
        LIFECYCLE["synchronized"] = True
    return True, new

def apply_session_data(content, stamp):
    if not isinstance(content, dict):
        return
    for index, entry in series_entries(content.get("StatusSeries")):
        if isinstance(entry, dict):
            accept_status(entry.get("SessionStatus"), entry_stamp(entry) or stamp, index)
    # An Inactive StatusSeries can also be the first pre-start signal.
    start = session_start(LIVE_DATA["SessionInfo"])
    if (not LIFECYCLE["has_started"] and LIFECYCLE["status"] == "Inactive"
        and start is not None and stamp is not None and stamp <= start):
        LIFECYCLE["synchronized"] = True
    for index, entry in series_entries(content.get("Series")):
        if isinstance(entry, dict) and index >= LIFECYCLE["series_index"] and "QualifyingPart" in entry:
            LIFECYCLE["qualifying_part"] = entry["QualifyingPart"]
            LIFECYCLE["series_index"] = index

def merge_live_feed(feed, content):
    if feed not in LIVE_DATA:
        return
    if isinstance(content, dict):
        if not isinstance(LIVE_DATA[feed], dict):
            LIVE_DATA[feed] = {}
        deep_update(LIVE_DATA[feed], content)
    elif isinstance(content, list):
        LIVE_DATA[feed] = content

def cache_key(year, circuit): return f"{year}_{circuit.replace(' ', '_').replace('/', '-')}"
def cache_path(year, circuit): return os.path.join("replay_cache", f"{cache_key(year, circuit)}.jsonl")
def index_path(year, circuit): return os.path.join("replay_cache", f"{cache_key(year, circuit)}.index.json")
def meta_path(year, circuit): return os.path.join("replay_cache", f"{cache_key(year, circuit)}.meta.json")

def is_fully_cached(year, circuit):
    for p in [cache_path(year, circuit), index_path(year, circuit), meta_path(year, circuit)]:
        if not os.path.exists(p): return False
    try:
        if load_meta(year, circuit).get("cache_version", 1) < CACHE_VERSION: return False
    except: return False
    return True

def save_meta(year, circuit, meta: dict):
    meta["cache_version"] = CACHE_VERSION
    with open(meta_path(year, circuit), 'w') as f: json.dump(meta, f)

def load_meta(year, circuit) -> dict:
    with open(meta_path(year, circuit), 'r') as f: return json.load(f)

def load_index(year, circuit) -> dict:
    with open(index_path(year, circuit), 'r') as f: return {float(k): v for k, v in json.load(f).items()}

def append_frames_to_cache(year, circuit, frames_dict: dict, byte_index: dict):
    with open(cache_path(year, circuit), 'ab') as f:
        for t_sec in sorted(frames_dict.keys()):
            byte_index[t_sec] = f.tell()
            f.write((json.dumps({"t": t_sec, **frames_dict[t_sec]}) + '\n').encode('utf-8'))

def save_index(year, circuit, byte_index: dict):
    with open(index_path(year, circuit), 'w') as f: json.dump(byte_index, f)

def read_chunk_from_cache(year, circuit, start_sec, end_sec) -> list:
    frames = []
    try: idx = load_index(year, circuit)
    except: idx = {}
    try:
        with open(cache_path(year, circuit), 'rb') as f:
            seek_t = start_sec
            while seek_t >= 0 and seek_t not in idx: seek_t -= 0.25
            if seek_t >= 0 and seek_t in idx: f.seek(idx[seek_t])
            for raw_line in f:
                try:
                    obj = json.loads(raw_line)
                    t = obj['t']
                    if t < start_sec: continue
                    if t > end_sec: break
                    frames.append(obj)
                except: continue
    except: pass
    return frames

def get_cache_size_mb(year, circuit) -> float:
    total = sum(os.path.getsize(p) for p in [cache_path(year, circuit), index_path(year, circuit), meta_path(year, circuit)] if os.path.exists(p))
    return round(total / (1024*1024), 1)

def wipe_partial_cache(year, circuit):
    for p in [cache_path(year, circuit), index_path(year, circuit), meta_path(year, circuit)]:
        if os.path.exists(p): os.remove(p)

def load_custom_pitlane(year, circuit):
    try:
        with open('pitlanes.json', 'r') as f: data = json.load(f)
        key = f"{year}_{circuit}"
        if key in data: return data[key]['x'], data[key]['y']
    except: pass
    return [], []

def load_session_data(year, circuit, status_cb=None):
    def _s(m):
        if status_cb: status_cb(m)
    _s(f"Downloading {year} {circuit}...")
    session = fastf1.get_session(year, circuit, 'R')
    session.load(telemetry=False, laps=True, weather=False, messages=True)
    session.load(telemetry=True)

    start_time = session.session_start_time
    race_length_secs = int(session.laps['Time'].max().total_seconds())
    try: t0 = int(session.laps['LapStartTime'].dropna().min().total_seconds())
    except: t0 = 0

    _s("Extracting Map & Laps...")
    leader_times = session.laps.groupby('LapNumber')['Time'].min().dt.total_seconds().to_dict()
    leader_start_times = session.laps.groupby('LapNumber')['LapStartTime'].min().dt.total_seconds().to_dict()
    
    leader_laps = session.laps[session.laps['Position'] == 1]
    leader_times_arr = leader_laps['Time'].dt.total_seconds().dropna().values
    leader_times_arr.sort()
    total_laps_race = len(leader_times_arr)
    
    fastest_lap = session.laps.pick_fastest()
    tel = fastest_lap.get_telemetry()
    
    track_x, track_y = tel['X'].values.tolist(), tel['Y'].values.tolist()
    track_z = tel['Z'].values.tolist() if 'Z' in tel else [0] * len(track_x)
    
    custom_px, custom_py = load_custom_pitlane(year, circuit)
    pit_x, pit_y = (custom_px, custom_py) if len(custom_px) > 0 else ([], [])

    _s("Finalizing Drivers...")
    driver_profiles, driver_pos_cache, driver_laps_cache = {}, {}, {}
    race_end_time = leader_times_arr[-1] if len(leader_times_arr) > 0 else 999999

    for drv in session.drivers:
        try:
            info = session.get_driver(drv)
            grid_pos = int(info.get('GridPosition', 20)) if pd.notna(info.get('GridPosition', 20)) else 20
            if grid_pos == 0: grid_pos = 20
            pos_data = session.pos_data[drv]
            drv_laps = session.laps.pick_driver(drv)
            valid_lap_times = drv_laps['Time'].dt.total_seconds().dropna().values

            is_dns = len(valid_lap_times) == 0 or (len(valid_lap_times) <= 2 and valid_lap_times[-1] < t0 + 120)
            if is_dns: continue

            driver_profiles[drv] = {
                "name": str(info['Abbreviation']), "num": str(drv),
                "grid": grid_pos, "color": "#" + str(info['TeamColor']).replace('#', '')
            }

            driver_pos_cache[drv] = {
                'time': pos_data['Time'].dt.total_seconds().values,
                'x': pos_data['X'].values, 'y': pos_data['Y'].values,
                'z': pos_data['Z'].values if 'Z' in pos_data else np.zeros_like(pos_data['X'].values)
            }
            
            pit_ins = drv_laps['PitInTime'].dropna().dt.total_seconds().values
            pit_outs = drv_laps['PitOutTime'].dropna().dt.total_seconds().values
            pit_intervals = [(p_in, pit_outs[pit_outs > p_in][0] if len(pit_outs[pit_outs > p_in]) > 0 else p_in + 60) for p_in in pit_ins]

            driver_laps_cache[drv] = {
                'times': drv_laps['Time'].dt.total_seconds().values,
                'start_times': drv_laps['LapStartTime'].dt.total_seconds().values,
                'pos': drv_laps['Position'].values,
                'compounds': drv_laps['Compound'].values,
                'life': drv_laps['TyreLife'].values,
                'pits': pd.notna(drv_laps['PitOutTime']).values,
                'pit_intervals': pit_intervals,
                'total_laps': len(drv_laps)
            }
        except: continue

    _s("Generating Race Control Messages...")
    rcms = []
    for _, row in session.race_control_messages.iterrows():
        try:
            t = row.get('Time') if pd.notna(row.get('Time')) else row.get('Date')
            if pd.isna(t): continue
            ft = int(t.total_seconds()) if hasattr(t, 'total_seconds') else int(t.timestamp() - start_time.timestamp())
            rcms.append({"frame": ft, "msg": str(row['Message'])})
        except: continue

    for drv, l_cache in driver_laps_cache.items():
        valid_t = [x for x in l_cache['times'] if pd.notna(x)]
        if valid_t and (race_end_time - valid_t[-1]) > 300:
            rcms.append({"frame": int(valid_t[-1] + 10), "msg": f"RETIREMENT: {driver_profiles.get(drv, {}).get('name', 'Unknown')} has stopped."})

    rcms.sort(key=lambda x: x['frame'])

    return {
        "race_length_secs": race_length_secs, "t0": t0, "track_x": track_x, "track_y": track_y, "track_z": track_z,
        "pit_x": pit_x, "pit_y": pit_y, "rcms": rcms, "leader_times": leader_times,
        "leader_start_times": leader_start_times, "leader_times_arr": leader_times_arr,
        "total_laps_race": total_laps_race,
        "driver_profiles": driver_profiles, "driver_pos_cache": driver_pos_cache, 
        "driver_laps_cache": driver_laps_cache
    }

def compute_frames_for_range(sd, t_start, t_end) -> dict:
    frames = {}
    leader_times, leader_start_times, leader_times_arr = sd["leader_times"], sd["leader_start_times"], sd["leader_times_arr"]
    driver_profiles, driver_pos_cache, driver_laps_cache = sd["driver_profiles"], sd["driver_pos_cache"], sd["driver_laps_cache"]
    pit_x, pit_y, t0 = sd["pit_x"], sd["pit_y"], sd["t0"]
    race_end_time = leader_times_arr[-1] if len(leader_times_arr) > 0 else 999999

    steps = int((t_end - t_start) * 4) + 1
    
    for step in range(steps):
        t_sec = round(t_start + step * 0.25, 2)
        frame_data = {"telemetry": [], "tower": []}
        temp_tower = []
        leader_laps_completed = int(np.searchsorted(leader_times_arr, t_sec, side='right'))

        for drv, profile in driver_profiles.items():
            l = driver_laps_cache.get(drv)
            p = driver_pos_cache.get(drv)
            if not l or not p or l['total_laps'] == 0: continue
            
            valid_times = [x for x in l['times'] if pd.notna(x)]
            last_lap_t = valid_times[-1] if valid_times else t0
            is_dnf = (race_end_time - last_lap_t) > 300
            
            if is_dnf and t_sec > last_lap_t + 45 and len(p['time']) > 0:
                cx_now, cy_now = float(np.interp(t_sec, p['time'], p['x'])), float(np.interp(t_sec, p['time'], p['y']))
                cx_past, cy_past = float(np.interp(t_sec - 30, p['time'], p['x'])), float(np.interp(t_sec - 30, p['time'], p['y']))
                if (cx_now - cx_past)**2 + (cy_now - cy_past)**2 < 1000: continue

            completed = int(np.searchsorted(l['times'], t_sec, side='right'))
            is_finished = completed >= l['total_laps']
            idx = min(completed, l['total_laps'] - 1)
            is_stopped = is_dnf and t_sec > last_lap_t
            math_t = last_lap_t if (is_finished and not is_dnf) else t_sec

            compound = str(l['compounds'][idx])[0] if str(l['compounds'][idx]) != 'nan' else 'U'
            tyre_age = int(l['life'][idx]) if not np.isnan(l['life'][idx]) else 0
            stops = int(l['pits'][idx])

            T_next = l['times'][idx]
            T_prev = l['start_times'][idx]
            if np.isnan(T_prev): T_prev = t0 if idx == 0 else l['times'][idx-1]
            if np.isnan(T_next): T_next = math_t + 100

            target_lap = idx + 1
            lead_T_next = leader_times.get(target_lap, race_end_time)
            lead_T_prev = leader_start_times.get(target_lap, t0)
            
            gap_next, gap_prev = max(0.0, T_next - lead_T_next), max(0.0, T_prev - lead_T_prev)
            if idx == 0: gap_prev = profile['grid'] * 1.5

            denom = max(0.1, T_next - T_prev)
            fraction = max(0.0, min(1.0, (math_t - T_prev) / denom))
            dynamic_gap = gap_prev + fraction * (gap_next - gap_prev)

            laps_down = max(0, leader_laps_completed - completed)
            sort_gap = dynamic_gap + (laps_down * 1000.0) + (50000.0 if is_stopped else 0)

            if len(p['time']) > 0:
                in_pit_lane = False
                cz = float(np.interp(math_t, p['time'], p['z'])) if 'z' in p else 0.0
                
                for (p_in, p_out) in l.get('pit_intervals', []):
                    if p_in <= math_t <= p_out:
                        in_pit_lane = True
                        if len(pit_x) > 0:
                            frac = max(0.0, min(1.0, (math_t - p_in) / max(0.1, p_out - p_in)))
                            idx_f = frac * (len(pit_x) - 1)
                            i1, i2 = int(np.floor(idx_f)), min(int(np.floor(idx_f)) + 1, len(pit_x) - 1)
                            sub = idx_f - i1
                            cx, cy = pit_x[i1] + sub * (pit_x[i2] - pit_x[i1]), pit_y[i1] + sub * (pit_y[i2] - pit_y[i1])
                        else:
                            cx, cy = float(np.interp(math_t, p['time'], p['x'])), float(np.interp(math_t, p['time'], p['y']))
                        break
                
                if not in_pit_lane: cx, cy = float(np.interp(math_t, p['time'], p['x'])), float(np.interp(math_t, p['time'], p['y']))
                frame_data["telemetry"].append({"name": profile["name"], "color": profile["color"], "x": cx, "y": cy, "z": cz})

            tc = ("#ffffff" if compound == 'H' else "#ffe600" if compound == 'M' else "#ff2a2a" if compound == 'S' else "#00e640" if compound == 'I' else "#00aaff")
            temp_tower.append({
                "name": profile["name"], "num": profile["num"], "color": profile["color"],
                "dynamic_gap": dynamic_gap, "sort_gap": sort_gap, "laps_comp": completed, 
                "is_stopped": is_stopped, "is_finished": (is_finished and not is_dnf),
                "tyre_color": tc, "tyre_age": tyre_age, "stops": stops
            })

        temp_tower.sort(key=lambda x: x['sort_gap'])
        
        if temp_tower:
            p1_gap, p1_laps = temp_tower[0]['dynamic_gap'], temp_tower[0]['laps_comp']
            pos = 1
            for car in temp_tower:
                gap_to_p1 = car['dynamic_gap'] - p1_gap
                laps_down = p1_laps - car['laps_comp']
                
                if car['is_stopped']: gap_str = "OUT"
                elif pos == 1: gap_str = "Winner" if car['is_finished'] else "Leader"
                elif laps_down >= 1 and gap_to_p1 > 70: gap_str = f"+{laps_down} LAP"
                else: gap_str = f"+{gap_to_p1:.3f}"

                frame_data["tower"].append({
                    "name": car["name"], "num": car["num"], "color": car["color"],
                    "pos": pos, "gap_secs": gap_to_p1 + (max(0, laps_down) * 85.0), "gap_str": gap_str,
                    "tyre_color": car["tyre_color"], "tyre_age": car["tyre_age"], "stops": car["stops"], "laps_comp": car["laps_comp"]
                })
                pos += 1

        frames[t_sec] = frame_data
    return frames

def compute_and_cache_race(year, circuit, status_cb=None, trigger_type="Auto (Background)"):
    compute_start = time.time()
    wipe_partial_cache(year, circuit)
    sd = load_session_data(year, circuit, status_cb=status_cb)
    byte_index = {}

    for chunk_start in range(sd["t0"], sd["race_length_secs"] + 1, COMPUTE_CHUNK_SIZE):
        chunk_end = min(chunk_start + COMPUTE_CHUNK_SIZE - 1, sd["race_length_secs"])
        frames = compute_frames_for_range(sd, chunk_start, chunk_end)
        append_frames_to_cache(year, circuit, frames, byte_index)
        del frames
        gc.collect()

    save_index(year, circuit, byte_index)
    save_meta(year, circuit, {
        "year": year, "circuit": circuit, "t0": sd["t0"], "total_seconds": sd["race_length_secs"],
        "total_laps": sd["total_laps_race"],
        "track": {"x": sd["track_x"], "y": sd["track_y"], "z": sd["track_z"], "px": sd["pit_x"], "py": sd["pit_y"]},
        "rcm": sd["rcms"],
        "compute_meta": {"trigger": trigger_type, "duration": round(time.time() - compute_start, 1), "timestamp": time.strftime("%b %d, %Y %H:%M")}
    })

async def background_precompute():
    await asyncio.sleep(15)
    races_done_today = 0
    for (year, circuit) in ALL_RACES:
        if is_fully_cached(year, circuit): continue
        if races_done_today >= RACES_PER_DAY:
            await asyncio.sleep(max(3600, (24 - races_done_today * PRECOMPUTE_INTERVAL_HOURS) * 3600))
            races_done_today = 0
        try:
            CACHE_STATUS[cache_key(year, circuit)] = "computing"
            await asyncio.to_thread(compute_and_cache_race, year, circuit, None, "Auto (Background)")
            CACHE_STATUS[cache_key(year, circuit)] = "done"
            races_done_today += 1
        except:
            CACHE_STATUS[cache_key(year, circuit)] = "failed"
            continue 
        if races_done_today < RACES_PER_DAY: await asyncio.sleep(PRECOMPUTE_INTERVAL_HOURS * 3600)

def _fmt_time(td):
    if pd.isna(td): return "-"
    return f"{int(td.total_seconds()//60)}:{td.total_seconds()%60:06.3f}"

def _extract_race(year, event, session_name='Race'):
    try:
        s = fastf1.get_session(year, event, session_name)
        s.load(telemetry=False, laps=True, weather=False, messages=False)
        res = []
        fastest_driver = None
        try: fastest_driver = s.laps.pick_fastest()['DriverNumber']
        except: pass
        for index, (_, row) in enumerate(s.results.iterrows()):
            drv = row['DriverNumber']
            stints, stops = [], 0
            try:
                drv_laps = s.laps.pick_driver(drv)
                if not drv_laps.empty:
                    for _, group in drv_laps.groupby('Stint'):
                        compound = group['Compound'].iloc[0]
                        compound = str(compound)[0] if pd.notna(compound) else 'U'
                        stints.append({"tyre": compound, "laps": len(group)})
                    stops = max(0, len(stints) - 1)
            except: pass
            
            # Position Fallback
            pos = row.get('Position')
            if pd.isna(pos): pos = row.get('ClassifiedPosition')
            try: pos = int(float(pos))
            except: pos = index + 1

            status = str(row.get('Status', ''))
            is_dsq = (status == 'Disqualified')

            if pos == 1: 
                gap_str = "Winner"
            elif is_dsq:
                gap_str = "DSQ"
            elif "Lap" in status:
                gap_str = status
            else:
                gap = row.get('Time')
                if pd.isna(gap): gap_str = status
                else: gap_str = f"+{gap.total_seconds():.3f}s"
                
            res.append({"pos": pos, "driver": str(row['Abbreviation']), "color": "#" + str(row['TeamColor']).replace('#', ''), "grid": int(row['GridPosition']) if pd.notna(row['GridPosition']) else 0, "gap": gap_str, "stops": stops, "fastest": (drv == fastest_driver), "stints": stints, "is_dsq": is_dsq})
        return res
    except: return []

def _extract_quali(year, event, session_name):
    """Segmented extraction with manual telemetry fallbacks for Sprint Qualifying"""
    try:
        # Step 1: Force accurate identifier for Sprints vs Normal Quali
        identifier = 'SQ' if 'Sprint' in session_name or 'SQ' in session_name else 'Q'
        s = fastf1.get_session(year, event, identifier)
        # Step 2: Critical Fix - messages=True allows segmented Q1/Q2/Q3 calculation
        s.load(telemetry=False, laps=True, weather=False, messages=True)
        
        res = []
        for index, (_, row) in enumerate(s.results.iterrows()):
            # Position Fallback
            pos = row.get('Position')
            if pd.isna(pos): pos = row.get('ClassifiedPosition')
            try: pos = int(float(pos))
            except: pos = index + 1

            status = str(row.get('Status', ''))
            is_dsq = (status == 'Disqualified')
            
            # Segment Column Logic (standard Q1 vs Sprint SQ1)
            cols = s.results.columns
            if 'Q1' in cols:
                q1, q2, q3 = _fmt_time(row.get('Q1')), _fmt_time(row.get('Q2')), _fmt_time(row.get('Q3'))
            elif 'SQ1' in cols:
                q1, q2, q3 = _fmt_time(row.get('SQ1')), _fmt_time(row.get('SQ2')), _fmt_time(row.get('SQ3'))
            elif 'BestLapTime' in cols:
                q1, q2, q3 = _fmt_time(row.get('BestLapTime')), "-", "-"
            else:
                q1, q2, q3 = "-", "-", "-"

            res.append({
                "pos": pos, 
                "driver": str(row['Abbreviation']), 
                "color": "#" + str(row['TeamColor']).replace('#', ''), 
                "q1": q1, "q2": q2, "q3": q3, 
                "is_dsq": is_dsq
            })
        return res
    except: return []

def _extract_fp_top3(year, event, session_name):
    try:
        s = fastf1.get_session(year, event, session_name)
        s.load(telemetry=False, laps=True, weather=False, messages=False)
        res = []
        results_df = s.results.dropna(subset=['Position']).sort_values(by='Position') if 'Position' in s.results else s.results.head(3)
        for _, row in results_df.head(3).iterrows():
            pos = row.get('Position')
            pos = int(pos) if pd.notna(pos) else 99
            res.append({"pos": pos, "driver": str(row['Abbreviation']), "color": "#" + str(row['TeamColor']).replace('#', ''), "time": _fmt_time(row.get('BestLapTime'))})
        return res
    except: return []

def _extract_fp_full(year, event, session_name):
    try:
        s = fastf1.get_session(year, event, session_name)
        s.load(telemetry=False, laps=True, weather=False, messages=False)
        res = []
        sorted_results = s.results.sort_values(by='Position')
        for _, row in sorted_results.iterrows():
            res.append({"pos": int(row['Position']) if pd.notna(row['Position']) else 99, "driver": str(row['Abbreviation']), "color": "#" + str(row['TeamColor']).replace('#', ''), "time": _fmt_time(row.get('BestLapTime')), "gap": str(row.get('Status', ''))})
        return res
    except: return []

def _generate_and_save_recap(target=None):
    print("[RECAP] Building Recap Data...")
    now = pd.Timestamp.utcnow().tz_localize(None)
    year = now.year
    if target:
        try:
            year = int(target["StartDate"][:4])
        except (KeyError, TypeError, ValueError):
            return
    schedule = fastf1.get_event_schedule(year)
    sessions_finished = []
    last_date = None
    if target:
        event_name = session_label(meeting(target).get("Name"))
        requested_name = session_label(target.get("Name"))
        matches = schedule[schedule["EventName"].map(session_label) == event_name]
        if len(matches) != 1 or not requested_name:
            return
        event = matches.iloc[0]
        for i in range(1, 6):
            name, date = event.get(f"Session{i}"), event.get(f"Session{i}DateUtc")
            if pd.notna(name) and pd.notna(date):
                sessions_finished.append(name)
                if session_label(name) == requested_name:
                    last_date = date
                    break
        if last_date is None:
            return
    else:
        past_events = schedule[schedule['Session1DateUtc'] + pd.Timedelta(hours=2, minutes=30) < now]
        if past_events.empty: return
        event = past_events.iloc[-1]
        for i in range(1, 6):
            date_col = f'Session{i}DateUtc'
            if date_col in event and pd.notna(event[date_col]):
                if event[date_col] + pd.Timedelta(hours=2, minutes=30) < now:
                    sessions_finished.append(event[f'Session{i}'])
                    last_date = event[date_col]
    if not sessions_finished: return
    last_session = sessions_finished[-1]
    is_off_week = (last_session == "Race")
    recap = {"is_recap": True, "recap_mode": "off_week" if is_off_week else "mid_weekend", "event_name": event['EventName'], "last_session": last_session, "timestamp": str(now)}
    
    if is_off_week:
        recap["race"] = _extract_race(year, event['EventName'], 'Race')
        recap["quali"] = _extract_quali(year, event['EventName'], 'Qualifying')
        
        fp_mapping = {'Practice 1': 'fp1', 'Practice 2': 'fp2', 'Practice 3': 'fp3'}
        for s_name in sessions_finished:
            if s_name in ['Sprint Shootout', 'Sprint Qualifying', 'SQ']:
                recap["sprint_quali"] = _extract_quali(year, event['EventName'], s_name)
            elif s_name == 'Sprint':
                recap["sprint"] = _extract_race(year, event['EventName'], s_name)
            elif s_name in fp_mapping:
                recap[fp_mapping[s_name]] = _extract_fp_top3(year, event['EventName'], s_name)
    else:
        if last_session in ['Qualifying', 'Sprint Shootout', 'Sprint Qualifying', 'SQ']:
            recap["results"] = _extract_quali(year, event['EventName'], last_session)
            recap["session_type"] = "Qualifying"
        elif last_session in ['Race', 'Sprint']:
            recap["results"] = _extract_race(year, event['EventName'], last_session)
            recap["session_type"] = "Race"
        else:
            recap["results"] = _extract_fp_full(year, event['EventName'], last_session)
            recap["session_type"] = "Practice"
            
    recap["season"] = year
    recap["session_date_utc"] = str(last_date)
    if target and session_key(target):
        recap["session_key"] = target["Key"]
    if not recap_has_results(recap):
        print("[RECAP] Results not ready; retaining previous cache")
        return
    atomic_json("recap_cache.json", recap)
    print("[RECAP] Recap Data Saved!")

async def build_recap_data():
    global recap_cache
    while True:
        recap_refresh.clear()
        async with live_lock:
            target = copy.deepcopy(LIFECYCLE["recap_target"])
        try:
            await asyncio.to_thread(_generate_and_save_recap, target or None)
            updated = await asyncio.to_thread(read_recap_cache)
            async with live_lock:
                before = session_view()
                recap_cache = updated
                if session_view() != before:
                    await publish_snapshot_locked()
        except Exception as e:
            print(f"[RECAP] Error generating recap: {e}")
        try:
            await asyncio.wait_for(recap_refresh.wait(), timeout=1800)
        except asyncio.TimeoutError:
            pass

@app.get("/")
def read_root():
   with open("landing002.html", "r", encoding="utf-8") as f: return HTMLResponse(content=f.read())
# LANDING-002 PNG assets stored beside this backend source.
@app.get("/landing-002/car-portrait")
def landing002_car_portrait():
   return FileResponse("browngp-9x16.png", media_type="image/png")

@app.get("/landing-002/car-landscape")
def landing002_car_landscape():
   return FileResponse("browngp-4x3.png", media_type="image/png")

@app.get("/landing-002")
def read_landing002():
   with open("landing002.html", "r", encoding="utf-8") as f: return HTMLResponse(content=f.read())

@app.get("/season")
def read_season():
   with open("season.html", "r", encoding="utf-8") as f: return HTMLResponse(content=f.read())
@app.get("/session-timing")
def read_session_timing():
   with open("index.html", "r") as f: return HTMLResponse(content=f.read())
@app.get("/replay")
def read_replay():
   with open("replay.html", "r") as f: return HTMLResponse(content=f.read())
@app.get("/mapper")
def read_mapper():
   with open("mapper.html", "r") as f: return HTMLResponse(content=f.read())
@app.get("/test")
def read_test():
   with open("test.html", "r") as f: return HTMLResponse(content=f.read())

async def _fetch_remote_json(session, url: str) -> dict:
    try:
        async with session.get(url, headers={"User-Agent": "BrownGP/1.0"}) as response:
            if response.status != 200:
                return {}
            return await response.json(content_type=None)
    except Exception:
        return {}

# Generated season-result cache, independent of FastF1 and replay caches.
# Cache files are runtime data; do not commit season_cache/ to Git.
SEASON_CACHE_DIR = "season_cache"
SEASON_CACHE_TTL = 900  # 15 minutes; completed rounds remain usable during outages.
_season_cache_lock = asyncio.Lock()

def _season_cache_read(key):
    path = os.path.join(SEASON_CACHE_DIR, key + ".json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            record = json.load(handle)
        if isinstance(record, dict) and isinstance(record.get("payload"), dict):
            return record
    except (OSError, ValueError, TypeError):
        pass
    return None

def _season_cache_write(key, payload):
    os.makedirs(SEASON_CACHE_DIR, exist_ok=True)
    path = os.path.join(SEASON_CACHE_DIR, key + ".json")
    temporary = path + "." + str(time.time_ns()) + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"saved_at": time.time(), "payload": payload}, handle)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)

async def _season_cached(key, fetcher):
    record = _season_cache_read(key)
    if record and time.time() - record.get("saved_at", 0) < SEASON_CACHE_TTL:
        return record["payload"]
    async with _season_cache_lock:
        record = _season_cache_read(key)
        if record and time.time() - record.get("saved_at", 0) < SEASON_CACHE_TTL:
            return record["payload"]
        try:
            payload = await fetcher()
            if not isinstance(payload, dict) or not payload.get("MRData", {}).get("RaceTable", {}).get("Races"):
                raise ValueError("Empty season result response")
            await asyncio.to_thread(_season_cache_write, key, payload)
            return payload
        except Exception as exc:
            print(f"[SEASON CACHE] {key}: {exc}")
            if record:
                return record["payload"]
            return {"MRData": {"RaceTable": {"Races": []}}}

async def _season_all_results(http_session, kind, year="current"):
    # Jolpica caps result records per page. Aggregate every offset into
    # complete per-round race objects before passing data to the existing UI.
    base = f"https://api.jolpi.ca/ergast/f1/{year}/{kind}.json"
    first = await _fetch_remote_json(http_session, base + "?limit=100&offset=0")
    meta = first.get("MRData", {})
    table = meta.get("RaceTable", {})
    if not isinstance(table.get("Races"), list):
        raise ValueError("Jolpica first page unavailable")
    total = int(meta.get("total", 0))
    limit = int(meta.get("limit", 100))
    if limit < 1 or total < 1:
        raise ValueError("Jolpica pagination metadata unavailable")
    offsets = range(limit, total, limit)
    pages = await asyncio.gather(*[
        _fetch_remote_json(http_session, base + f"?limit=100&offset={offset}")
        for offset in offsets
    ])
    by_round = {}
    field = "Results" if kind == "results" else "SprintResults"
    for page in [first, *pages]:
        races = page.get("MRData", {}).get("RaceTable", {}).get("Races")
        if not isinstance(races, list):
            raise ValueError("Jolpica result page unavailable")
        for race in races:
            round_key = str(race.get("round", ""))
            if not round_key:
                continue
            if round_key not in by_round:
                by_round[round_key] = dict(race)
                by_round[round_key][field] = []
            by_round[round_key][field].extend(race.get(field, []))
    if sum(len(r.get(field, [])) for r in by_round.values()) < total:
        raise ValueError("Incomplete Jolpica result pagination")
    merged = dict(first)
    merged["MRData"] = dict(meta)
    merged["MRData"]["RaceTable"] = dict(table)
    merged["MRData"]["RaceTable"]["Races"] = sorted(
        by_round.values(), key=lambda race: int(race["round"])
    )
    return merged

@app.get("/api/season-data")
async def get_season_data():
    urls = {
        "drivers": "https://api.jolpi.ca/ergast/f1/current/driverStandings.json",
        "constructors": "https://api.jolpi.ca/ergast/f1/current/constructorStandings.json",
        "schedule": "https://api.jolpi.ca/ergast/f1/current.json?limit=100",
        "headshots": "https://api.openf1.org/v1/drivers?session_key=latest",
    }
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as http_session:
        async def history(kind):
            return await _season_cached(
                "2026_" + kind,
                lambda: _season_all_results(http_session, kind)
            )
        tasks = [_fetch_remote_json(http_session, url) for url in urls.values()]
        payloads = await asyncio.gather(*tasks, history("results"), history("sprint"))
    return JSONResponse(dict(zip([*urls.keys(), "results", "sprints"], payloads)))

# LANDING-003: historical Overview only. Current-season Results/Calendar APIs stay unchanged.
# Historical JSON is small generated data and remains outside Git source control.
_HISTORICAL_OVERVIEW_YEARS = (2024, 2025)

def _historical_overview_valid(payload):
    if not isinstance(payload, dict):
        return False
    for kind in ("drivers", "constructors"):
        standings = (payload.get(kind) or {}).get("MRData", {}).get("StandingsTable", {}).get("StandingsLists", [])
        if not standings or not standings[0].get("DriverStandings" if kind == "drivers" else "ConstructorStandings"):
            return False
    races = (payload.get("schedule") or {}).get("MRData", {}).get("RaceTable", {}).get("Races", [])
    results = (payload.get("results") or {}).get("MRData", {}).get("RaceTable", {}).get("Races", [])
    return bool(races and results and len(results) == len(races))

async def _historical_overview_bundle(year):
    prefix = f"https://api.jolpi.ca/ergast/f1/{year}"
    timeout = aiohttp.ClientTimeout(total=60)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        urls = {
            "drivers": f"{prefix}/driverStandings.json",
            "constructors": f"{prefix}/constructorStandings.json",
            "schedule": f"{prefix}.json?limit=100",
        }
        async def all_results(kind):
            return await _season_all_results(session, kind, year=year)
        keys = list(urls)
        responses = await asyncio.gather(
            *[_fetch_remote_json(session, urls[key]) for key in keys],
            all_results("results"), all_results("sprint")
        )
        return dict(zip([*keys, "results", "sprints"], responses))

@app.get("/api/season-overview/{year}")
async def get_historical_overview_data(year: int):
    if year not in _HISTORICAL_OVERVIEW_YEARS:
        return JSONResponse({"error": "Historical Overview supports 2024 and 2025 only"}, status_code=400)
    key = f"overview_{year}_v1"
    record = _season_cache_read(key)
    if record and _historical_overview_valid(record.get("payload")):
        return JSONResponse(record["payload"])
    async with _season_cache_lock:
        record = _season_cache_read(key)
        if record and _historical_overview_valid(record.get("payload")):
            return JSONResponse(record["payload"])
        try:
            payload = await _historical_overview_bundle(year)
            if not _historical_overview_valid(payload):
                raise ValueError("Historical overview response incomplete")
            await asyncio.to_thread(_season_cache_write, key, payload)
            return JSONResponse(payload)
        except Exception as exc:
            print(f"[HISTORICAL OVERVIEW] {year}: {exc}")
            return JSONResponse({"error": "Historical season temporarily unavailable"}, status_code=503)

def _season_alpha_items(payload):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("results", "items", "events"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    data = payload.get("data")
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("results", "items", "events"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def _season_alpha_round_id(schedule_payload, round_number: int):
    for item in _season_alpha_items(schedule_payload):
        if not isinstance(item, dict):
            continue
        round_info = item.get("round")
        candidate = round_info if round_info is not None else item.get("round_number")
        if isinstance(candidate, dict):
            candidate = candidate.get("number") or candidate.get("round_number")
        try:
            if int(candidate) != int(round_number):
                continue
        except (TypeError, ValueError):
            continue
        round_id = None
        if isinstance(round_info, dict):
            round_id = round_info.get("id")
        if not round_id:
            round_id = item.get("round_id") or item.get("id")
        if isinstance(round_id, dict):
            round_id = round_id.get("id")
        if round_id:
            return str(round_id)
    return None


def _season_alpha_sprint_quali_to_ergast(payload, round_number: int):
    def _alpha_time(value):
        if isinstance(value, dict):
            value = value.get("time") or value.get("value")
        return value or ""

    rows = []
    for position, item in enumerate(_season_alpha_items(payload), start=1):
        if not isinstance(item, dict):
            continue

        driver = item.get("driver") or {}
        team = item.get("team") or item.get("constructor") or {}

        # Alpha SQ results store the classification/times inside a
        # per-driver "components" entry rather than on the driver wrapper.
        components = item.get("components") or []
        component = {}
        if isinstance(components, list):
            component = next((value for value in components if isinstance(value, dict)), {})
        elif isinstance(components, dict):
            component = components

        result_position = (
            component.get("position")
            or component.get("position_text")
            or item.get("position")
            or item.get("rank")
            or position
        )
        code = driver.get("code") or driver.get("abbreviation") or driver.get("driver_code") or ""

        q1 = _alpha_time(component.get("SQ1") or component.get("sq1") or item.get("SQ1") or item.get("q1"))
        q2 = _alpha_time(component.get("SQ2") or component.get("sq2") or item.get("SQ2") or item.get("q2"))
        q3 = _alpha_time(component.get("SQ3") or component.get("sq3") or item.get("SQ3") or item.get("q3"))

        if not (q1 or q2 or q3):
            times = component.get("times") or item.get("times") or item.get("session_times") or []
            if isinstance(times, list):
                values = [_alpha_time(value) for value in times[:3]]
                q1 = values[0] if len(values) > 0 else ""
                q2 = values[1] if len(values) > 1 else ""
                q3 = values[2] if len(values) > 2 else ""

        fastest = _alpha_time(component.get("fastest_time") or component.get("time") or item.get("fastest_time") or item.get("time"))
        rows.append({
            "position": str(result_position),
            "Driver": {
                "driverId": driver.get("ergast_id") or driver.get("id") or "",
                "code": code,
                "givenName": driver.get("given_name") or driver.get("givenName") or "",
                "familyName": driver.get("family_name") or driver.get("familyName") or "",
            },
            "Constructor": {
                "constructorId": team.get("ergast_id") or team.get("id") or "",
                "name": team.get("name") or team.get("team_name") or "",
            },
            "Q1": q1 or fastest or "",
            "Q2": q2 or "",
            "Q3": q3 or "",
        })

    return {
        "MRData": {
            "RaceTable": {
                "season": "2026",
                "round": str(round_number),
                "Races": [{"season": "2026", "round": str(round_number), "SprintQualifyingResults": rows}],
            }
        }
    }


@app.get("/api/season-results")
async def get_season_results(round: int, session: str = "results"):
    allowed = {"results", "qualifying", "sprint", "sprintQualifying"}
    if session not in allowed:
        return JSONResponse({"MRData": {"RaceTable": {"Races": []}}}, status_code=400)
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as http_session:
        if session in ("results", "sprint"):
            history_kind = "results" if session == "results" else "sprint"
            history = await _season_cached(
                "2026_" + history_kind,
                lambda: _season_all_results(http_session, history_kind)
            )
            meta = history.get("MRData", {})
            table = meta.get("RaceTable", {})
            selected = [race for race in table.get("Races", []) if str(race.get("round")) == str(round)]
            response = {"MRData": dict(meta)}
            response["MRData"]["RaceTable"] = dict(table)
            response["MRData"]["RaceTable"]["Races"] = selected
            return JSONResponse(response)
        if session == "sprintQualifying":
            async def fetch_sprint_qualifying():
                schedule = await _fetch_remote_json(
                    http_session, "https://api.jolpi.ca/f1/alpha/schedules/2026/"
                )
                round_id = _season_alpha_round_id(schedule, round)
                if not round_id:
                    return {"MRData": {"RaceTable": {"Races": []}}}
                payload = await _fetch_remote_json(
                    http_session, f"https://api.jolpi.ca/f1/alpha/results/{round_id}/SQ/"
                )
                return _season_alpha_sprint_quali_to_ergast(payload, round)
            payload = await _season_cached(
                f"2026_round_{round}_sprintQualifying", fetch_sprint_qualifying
            )
            return JSONResponse(payload)
        async def fetch_qualifying():
            url = f"https://api.jolpi.ca/ergast/f1/current/{round}/qualifying.json?limit=100"
            return await _fetch_remote_json(http_session, url)
        payload = await _season_cached(f"2026_round_{round}_qualifying", fetch_qualifying)
    return JSONResponse(payload)

@app.get("/api/track-map")
async def get_track_map(event: str, year: int = 2026):
    return JSONResponse(await asyncio.to_thread(_get_track_map, event, year))

@app.get("/api/session")
async def get_session():
    return session_view()

@app.get("/api/timing")
async def get_timing(): return LIVE_DATA.get("TimingData", {})
@app.get("/api/timingapp")
async def get_timing_app(): return LIVE_DATA.get("TimingAppData", {})
@app.get("/api/messages")
async def get_messages(): return LIVE_DATA.get("RaceControlMessages", {})
@app.get("/api/drivers")
async def get_drivers(): return LIVE_DATA.get("DriverList", {})
@app.get("/api/cache-status")
def get_cache_status():
    by_year = {}
    for (year, circuit) in ALL_RACES:
        by_year.setdefault(year, [])
        key = cache_key(year, circuit)
        if is_fully_cached(year, circuit):
            meta = load_meta(year, circuit)
            cm = meta.get("compute_meta", {"trigger": "Unknown", "duration": 0, "timestamp": "Unknown"})
            by_year[year].append({"circuit": circuit, "status": "cached", "size_mb": get_cache_size_mb(year, circuit), "trigger": cm["trigger"], "duration": cm["duration"], "timestamp": cm["timestamp"]})
        else:
            by_year[year].append({"circuit": circuit, "status": CACHE_STATUS.get(key, "pending"), "size_mb": 0, "trigger": "-", "duration": 0, "timestamp": "-"})
    return JSONResponse({str(y): by_year[y] for y in sorted(by_year.keys(), reverse=True)})

connected_clients = set()

def snapshot_payload():
    return {"type": "session_snapshot",
            **{feed: value for feed, value in LIVE_DATA.items() if feed != "SessionInfo"},
            "SessionInfo": session_view()}

async def broadcast_locked(payload):
    if not connected_clients:
        return
    raw = json.dumps(payload, separators=(",", ":"))
    async def send(client):
        try:
            await asyncio.wait_for(client.send_text(raw), timeout=2)
        except Exception:
            connected_clients.discard(client)
            try:
                await asyncio.wait_for(client.close(), timeout=1)
            except Exception:
                pass
    await asyncio.gather(*(send(client) for client in list(connected_clients)))

async def publish_snapshot_locked():
    await broadcast_locked(snapshot_payload())

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    try:
        async with live_lock:
            await asyncio.wait_for(websocket.send_text(json.dumps(snapshot_payload())), timeout=5)
            connected_clients.add(websocket)
        while True:
            await websocket.receive_text()
    except Exception:
        pass
    finally:
        connected_clients.discard(websocket)

@app.websocket("/ws/replay")
async def replay_ws_endpoint(websocket: WebSocket):
    await websocket.accept()
    meta, year, circuit = None, None, None
    async def send(obj):
        try: await websocket.send_text(json.dumps(obj))
        except: pass
    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            action = msg.get("action")
            if action == "init":
                year, circuit = msg['year'], msg['circuit']
                if is_fully_cached(year, circuit):
                    await send({"type": "status", "message": "Loading from cache..."})
                    try:
                        meta = await asyncio.to_thread(load_meta, year, circuit)
                        await send({"type": "init_data", "track": meta["track"], "rcm": meta["rcm"], "total_seconds": meta["total_seconds"], "start_t0": meta["t0"], "total_laps": meta.get("total_laps", 50)})
                    except Exception: await send({"type": "error", "message": traceback.format_exc()})
                else:
                    status_log = []
                    def status_cb(m): status_log.append(m)
                    task = asyncio.create_task(asyncio.to_thread(compute_and_cache_race, year, circuit, status_cb, "User Requested (Slow Path)"))
                    last_sent = ""
                    while not task.done():
                        if status_log and status_log[-1] != last_sent:
                            last_sent = status_log[-1]
                            await send({"type": "status", "message": last_sent})
                        await asyncio.sleep(3)
                    try: task.result()
                    except Exception:
                        await send({"type": "error", "message": traceback.format_exc()})
                        continue
                    meta = await asyncio.to_thread(load_meta, year, circuit)
                    await send({"type": "init_data", "track": meta["track"], "rcm": meta["rcm"], "total_seconds": meta["total_seconds"], "start_t0": meta["t0"], "total_laps": meta.get("total_laps", 50)})
            elif action == "get_chunk":
                if meta is None: continue
                start_sec, end_sec = msg['start_sec'], min(msg['end_sec'], meta["total_seconds"])
                frames = await asyncio.to_thread(read_chunk_from_cache, year, circuit, start_sec, end_sec)
                frames_dict = {f["t"]: f for f in frames}
                padded = []
                steps = int((end_sec - start_sec) * 4) + 1
                for step in range(steps):
                    t_sec = round(start_sec + step * 0.25, 2)
                    padded.append(frames_dict.get(t_sec, {"t": t_sec, "telemetry": [], "tower": []}))
                await send({"type": "chunk_data", "start_sec": start_sec, "end_sec": end_sec, "frames": padded})
                del frames, padded
                gc.collect()
    except websockets.exceptions.ConnectionClosed: pass
    finally: meta = None; gc.collect()

def _build_fallback_roster():
    print("[ROSTER] Building offline decoder ring from FastF1 cache...")
    try:
        session = fastf1.get_session(2026, 'Japan', 'R')
        session.load(telemetry=False, weather=False, messages=False, laps=False)
        roster = {}
        for drv in session.drivers:
            try:
                info = session.get_driver(drv)
                roster[str(drv)] = {"Tla": str(info['Abbreviation']), "TeamColour": str(info['TeamColor']).replace('#', ''), "FirstName": str(info['FirstName']), "LastName": str(info['LastName']), "Line": int(drv)}
            except: pass
        if roster:
            return roster
    except Exception as e:
        print(f"[ROSTER] Failed to build fallback roster: {e}")

async def install_fallback_roster():
    roster = await asyncio.to_thread(_build_fallback_roster)
    if not roster:
        return
    async with live_lock:
        if not session_key(LIVE_DATA["SessionInfo"]) and not LIFECYCLE["genuine_roster"] and not LIVE_DATA["DriverList"]:
            LIVE_DATA["DriverList"] = roster
            print("[ROSTER] Offline decoder ring successfully locked in!")
            await publish_snapshot_locked()

# Proven authenticated SignalRCore configuration from session-test.py.
TOKEN_FILE = os.path.expanduser('~/.config/brown-gp/f1-token')
NEGOTIATE_URL = 'https://livetiming.formula1.com/signalrcore/negotiate'
WS_URL = 'wss://livetiming.formula1.com/signalrcore'
RECONNECT_DELAY = 5
TOKEN_CHECK_INTERVAL = 5
TOPICS = [
    'Heartbeat', 'CarData.z', 'Position.z', 'ExtrapolatedClock',
    'TopThree', 'RcmSeries', 'TimingStats', 'TimingAppData',
    'WeatherData', 'TrackStatus', 'DriverList', 'RaceControlMessages',
    'SessionInfo', 'SessionData', 'LapCount', 'TimingData',
]
HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36'
    ),
    'Origin': 'https://www.formula1.com',
    'Referer': 'https://www.formula1.com/',
}

stop_event = threading.Event()
worker_thread = None
feed_task = None
feed_queue = None
event_loop = None
background_tasks = []
connection_attempt = 0

def load_access_token():
    if not os.path.exists(TOKEN_FILE):
        raise RuntimeError('Token file not found: ' + TOKEN_FILE)
    with open(TOKEN_FILE, 'r', encoding='utf-8') as f:
        raw = f.read().strip()
    if not raw:
        raise RuntimeError('Token file is empty')
    if raw.startswith('eyJ'):
        return raw
    try:
        obj = json.loads(urllib.parse.unquote(raw))
    except Exception as exc:
        raise RuntimeError('Could not decode login-session cookie') from exc
    candidates = []
    if isinstance(obj, dict):
        candidates.extend(obj.get(k) for k in (
            'subscriptionToken', 'accessToken', 'activationToken', 'token'
        ))
        data = obj.get('data')
        if isinstance(data, dict):
            candidates.extend(data.get(k) for k in (
                'subscriptionToken', 'accessToken', 'activationToken', 'token'
            ))
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            return candidate
    raise RuntimeError('No access token found in login-session cookie')


def token_signature():
    stat = os.stat(TOKEN_FILE)
    return stat.st_mtime_ns, stat.st_size


def get_aws_cookie():
    headers = dict(HEADERS)
    try:
        response = requests.options(
            NEGOTIATE_URL, headers=headers, timeout=10,
        )
        cookie = response.cookies.get('AWSALBCORS')
        if cookie:
            headers['Cookie'] = 'AWSALBCORS=' + cookie
            print('[SIGNALR] AWSALBCORS cookie received')
        else:
            print('[SIGNALR] No AWSALBCORS cookie (OPTIONS %s)' % response.status_code)
    except Exception as exc:
        print('[SIGNALR] Pre-negotiate warning: %s' % type(exc).__name__)
    return headers


def queue_feed(attempt, feed, content, stamp=None):
    if not stop_event.is_set() and event_loop is not None and feed_queue is not None:
        try:
            event_loop.call_soon_threadsafe(feed_queue.put_nowait, (attempt, feed, content, stamp))
        except RuntimeError:
            pass

def signalr_attempt(attempt):
    disconnected, opened = threading.Event(), threading.Event()
    hub = None
    refresh = False
    try:
        signature = token_signature()
        access_token = load_access_token()
        if token_signature() != signature:
            return True
        headers = get_aws_cookie()
        if stop_event.is_set():
            return False
        hub = (HubConnectionBuilder().with_url(
            WS_URL, options={"verify_ssl": True,
                             "access_token_factory": lambda: access_token,
                             "headers": headers}).build())

        def on_open(*_args):
            if not disconnected.is_set():
                opened.set()
                queue_feed(attempt, "_connection", (True, False))
                print("[SIGNALR] F1 WebSocket connected")

        def on_close(*_args):
            disconnected.set()
            queue_feed(attempt, "_connection", (False, False))
            print("[SIGNALR] F1 WebSocket closed")

        def on_error(*_args):
            print("[SIGNALR] SignalR callback error")

        def on_feed(message):
            if disconnected.is_set() or not isinstance(message, list) or len(message) < 2:
                return
            stamp = utc_stamp(message[2]) if len(message) > 2 else None
            queue_feed(attempt, str(message[0]), message[1], stamp)

        def on_subscription_complete(message):
            # Diagnose only shape, not contents. F1's snapshot contract has
            # not been verified; do not merge speculative completion data.
            result = getattr(message, "result", None)
            if isinstance(result, dict):
                keys = sorted(k for k in result if k in TOPICS)
                print("[SIGNALR] Subscribe completion feed keys:", ", ".join(keys) or "(none)")
            else:
                print("[SIGNALR] Subscribe completion result type:", type(result).__name__)

        hub.on_open(on_open)
        hub.on_close(on_close)
        hub.on_error(on_error)
        hub.on("feed", on_feed)
        hub.start()
        if stop_event.wait(1):
            return False
        if not opened.is_set() and not opened.wait(10):
            raise RuntimeError("SignalR handshake not confirmed")
        if disconnected.is_set() or stop_event.is_set():
            return False
        hub.send("Subscribe", [TOPICS], on_subscription_complete)
        if not disconnected.is_set():
            queue_feed(attempt, "_connection", (True, True))
        print("[SIGNALR] Subscription request sent for", len(TOPICS), "feeds")
        next_check = time.monotonic() + TOKEN_CHECK_INTERVAL
        while not stop_event.is_set() and not disconnected.wait(1):
            if time.monotonic() < next_check:
                continue
            next_check = time.monotonic() + TOKEN_CHECK_INTERVAL
            try:
                changed = token_signature() != signature
            except OSError:
                changed = False
            if changed:
                print("[SIGNALR] Token file changed; re-authenticating")
                refresh = True
                break
    except Exception as exc:
        print("[SIGNALR] Connection error:", type(exc).__name__)
    finally:
        disconnected.set()
        if hub is not None:
            try:
                hub.stop()
            except Exception:
                pass
        queue_feed(attempt, "_connection", (False, False))
    return refresh

def signalr_worker():
    attempt = 0
    while not stop_event.is_set():
        attempt += 1
        print("[SIGNALR] Authenticated connection attempt", attempt)
        if not signalr_attempt(attempt):
            stop_event.wait(RECONNECT_DELAY)

async def apply_feed(feed, content, stamp=None):
    async with live_lock:
        if isinstance(content, str) and len(content) > 50 and feed in ("CarData.z", "Position.z"):
            try:
                content = json.loads(zlib.decompress(base64.b64decode(content), -zlib.MAX_WBITS))
                feed = feed.replace(".z", "")
            except Exception:
                pass
        before_mode, before_status = display_mode(), LIFECYCLE["status"]
        new = False
        metadata_change = False
        current = session_key(LIVE_DATA["SessionInfo"])
        first = LIFECYCLE["identity_time"]
        if first is not None and stamp is not None and stamp < first:
            return
        if feed == "SessionInfo":
            accepted, new = apply_session_info(content, stamp)
            if not accepted:
                return
            metadata_change = True
        elif current:
            if feed == "DriverList" and isinstance(content, dict):
                if not LIFECYCLE["genuine_roster"]:
                    LIVE_DATA["DriverList"] = {}
                LIFECYCLE["genuine_roster"] = True
                metadata_change = True
            if feed == "SessionData":
                apply_session_data(content, stamp)
                metadata_change = True
            merge_live_feed(feed, content)
            if feed == "ExtrapolatedClock" and isinstance(content, dict) and content.get("Remaining") is not None:
                LIVE_DATA["SessionInfo"]["SessionTimeToSession"] = content["Remaining"]
        elif feed == "Position":
            merge_live_feed(feed, content)
        if metadata_change:
            persist_session()
        transition = new or before_mode != display_mode() or before_status != LIFECYCLE["status"]
        if transition:
            await publish_snapshot_locked()
        if feed == "SessionInfo":
            if not transition:
                await broadcast_locked({"type": "live_update", "SessionInfo": session_view()})
        else:
            # Preserve all production feed distribution; unidentified updates
            # are not accumulated into a future session's retained timing state.
            payload = {"type": "live_update", feed: content}
            if feed in ("ExtrapolatedClock", "SessionData"):
                payload["SessionInfo"] = session_view()
            await broadcast_locked(payload)

async def consume_feeds():
    global upstream_connected, upstream_subscribed, connection_attempt
    while True:
        attempt, feed, content, stamp = await feed_queue.get()
        try:
            if attempt < connection_attempt:
                continue
            connection_attempt = attempt
            if feed == "_connection":
                async with live_lock:
                    if (upstream_connected, upstream_subscribed) != content:
                        upstream_connected, upstream_subscribed = content
                        await publish_snapshot_locked()
            else:
                await apply_feed(feed, content, stamp)
        except Exception as exc:
            print("[SIGNALR] Feed processing error:", type(exc).__name__)
        finally:
            feed_queue.task_done()

async def f1_signalr_client():
    global worker_thread, feed_task, feed_queue, event_loop
    event_loop = asyncio.get_running_loop()
    feed_queue = asyncio.Queue()
    stop_event.clear()
    for name in ("SignalRCoreClient", "signalrcore", "websocket"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    feed_task = asyncio.create_task(consume_feeds())
    worker_thread = threading.Thread(target=signalr_worker, name="f1-production-signalrcore", daemon=True)
    worker_thread.start()

async def data_engine(): pass

@app.on_event("startup")
async def startup_event():
    global recap_cache
    restore_session()
    recap_cache = read_recap_cache()
    await f1_signalr_client()
    background_tasks.extend([
        asyncio.create_task(install_fallback_roster()),
        asyncio.create_task(data_engine()),
        asyncio.create_task(background_precompute()),
        asyncio.create_task(build_recap_data()),
    ])
    print("[STARTUP] Server ready. Background tasks launched.")

@app.on_event("shutdown")
async def shutdown_event():
    stop_event.set()
    if worker_thread is not None:
        await asyncio.to_thread(worker_thread.join, 25)
        if worker_thread.is_alive():
            print("[SIGNALR] Worker did not stop within shutdown timeout")
    if feed_task is not None:
        try:
            await asyncio.wait_for(feed_queue.join(), timeout=3)
        except asyncio.TimeoutError:
            pass
        feed_task.cancel()
        await asyncio.gather(feed_task, return_exceptions=True)
    for task in background_tasks:
        task.cancel()
    await asyncio.gather(*background_tasks, return_exceptions=True)
    background_tasks.clear()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=10000)
