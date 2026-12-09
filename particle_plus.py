#!/usr/bin/env python3
"""
Particle Plus 7000 Series — noether logger + GitHub Pages dashboard
Usage:
    python3 particle_plus.py --sample     run scheduled sampling 24/7
    python3 particle_plus.py --sync       one-shot sync all records to CSV
    python3 particle_plus.py --live       stream live current data to CSV
    python3 particle_plus.py --dashboard  push CSV to GitHub and update plot
    python3 particle_plus.py --all        run everything (recommended for tmux)
"""

import argparse
import struct
import csv
import time
import os
import signal
import socket
import subprocess
import sys
from datetime import datetime, timedelta

# ─── CONFIG ───────────────────────────────────────────────────────────────────
# Optional: load from config.yaml / config.local.yaml (Feature 3)
# Falls back to hardcoded values if config loading fails (backwards compatible)

try:
    from features.config_loader import load_config
    _CONFIG = load_config(os.path.dirname(os.path.abspath(__file__)))
    _USE_CONFIG = True
except Exception as _e:
    print(f"[WARN] Config loader not available ({_e}), using hardcoded defaults")
    _CONFIG = None
    _USE_CONFIG = False

# Helper to get config value with fallback to hardcoded default
def _cfg(section, key, default):
    if _USE_CONFIG and _CONFIG:
        try:
            return _CONFIG.get(section, {}).get(key, default)
        except Exception:
            return default
    return default

COUNTER_IP   = _cfg('counter', 'ip', '10.66.66.68')
PORT         = _cfg('counter', 'port', 502)
COUNTER_MODEL = _cfg('counter', 'model', 'particles_plus_7301')
LIGHTHOUSE = COUNTER_MODEL == 'lighthouse_5016'
LIGHTHOUSE_POLL_S = _cfg('counter', 'poll_interval_s', 10)

BASE_DIR         = os.path.dirname(os.path.abspath(__file__))
DATA_DIR         = f'{BASE_DIR}/data'

# The permanent archive (and its sync-state file) lives in the cluster
# project space when available, so it survives fresh `git clone`s — a new
# checkout can just run the server against the existing data. Falls back to
# the repo-local data/ dir where that path doesn't exist (e.g. Mac dev).
PROJECT_DATA_DIR = _cfg('paths', 'project_data_dir', '/project/dune/slow_control/particle_plus')
try:
    if os.path.isdir(os.path.dirname(PROJECT_DATA_DIR)):
        os.makedirs(PROJECT_DATA_DIR, exist_ok=True)
except OSError:
    pass
ARCHIVE_DIR      = PROJECT_DATA_DIR if os.path.isdir(PROJECT_DATA_DIR) else DATA_DIR

ARCHIVE_CSV      = f'{ARCHIVE_DIR}/measurement_archive.csv'   # all data, never in git
LIVE_CSV         = f'{DATA_DIR}/live.csv'                     # 30-day particle window, GitHub
ENV_SNAPSHOT_CSV = f'{DATA_DIR}/env_live.csv'                 # 10s env snapshots, GitHub
COUNTER_STATE    = f'{ARCHIVE_DIR}/counter_state.json'        # tracks last synced record
SESSION_FILE     = f'{DATA_DIR}/session_baseline.txt'
LOG_FILE         = f'{BASE_DIR}/sync_log.txt'
PID_FILE         = f'{BASE_DIR}/particle_plus.pid'

if LIGHTHOUSE:
    from features.lighthouse_5016 import CHANNELS_UM
    ARCHIVE_DIR = f'{ARCHIVE_DIR}/lighthouse_5016'
    ARCHIVE_CSV = f'{ARCHIVE_DIR}/measurement_archive.csv'
    LIVE_CSV = f'{DATA_DIR}/lighthouse_5016/live.csv'
    ENV_SNAPSHOT_CSV = f'{DATA_DIR}/lighthouse_5016/env_live.csv'

# sampling schedule
SAMPLE_TIME_S       = _cfg('sampling', 'sample_time_s', 60)
HOLD_TIME_S         = _cfg('sampling', 'hold_time_s', 0)
DELAY_TIME_S        = _cfg('sampling', 'delay_time_s', 5)
CYCLES              = _cfg('sampling', 'cycles', 0)

# sync/erase
ERASE_AFTER_SYNC    = _cfg('sync', 'erase_after_sync', False)
MIN_RECORDS_TO_SYNC = _cfg('sync', 'min_records_to_sync', 1)
TRIM_CAP            = _cfg('sync', 'trim_cap', 20000)

# github — repo root = BASE_DIR so index.html lands at root (GitHub Pages)
# IMPORTANT: GITHUB_ENABLED defaults to FALSE for safety (monitoring only)
# Set to true in config.local.yaml ONLY if you want auto-push to GitHub Pages
GITHUB_ENABLED      = _cfg('github', 'enabled', False)
GITHUB_REPO_DIR     = _cfg('github', 'repo_dir', None) or BASE_DIR
GITHUB_BRANCH       = _cfg('github', 'branch', 'main')
GITHUB_REMOTE       = _cfg('github', 'remote', 'origin')
GITHUB_PUSH_INTERVAL_S = _cfg('github', 'push_interval_s', 300)

# Counter admin password — must be written to register 1000 BEFORE any Protected
# Write (PW) register can be written.  Registers 1016 (Date) and 1027 (Time) are
# R+PW, so without this the clock writes silently fail and date/time stay empty.
# Default is empty string (no password set).  Change if a password was configured.
COUNTER_PASSWORD    = _cfg('counter', 'password', '')

# ──────────────────────────────────────────────────────────────────────────────

# ─── CONNECTION STATE ─────────────────────────────────────────────────────────
_counter_online = True
_last_seen      = None   # datetime of last successful data pull

import threading
import queue
_modbus_lock = threading.Lock()   # only one thread talks to the counter at a time

# Background processing queue for heavy work (CSV rebuild, GitHub push)
# This allows us to do expensive operations during the 60s counting phase
# instead of blocking between samples
_background_queue = queue.Queue()
_background_thread = None
# ──────────────────────────────────────────────────────────────────────────────


# ─── LOGGING ──────────────────────────────────────────────────────────────────

def log(msg, level='INFO'):
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{timestamp}] [{level}] {msg}"
    print(line)
    with open(LOG_FILE, 'a') as f:
        f.write(line + '\n')


# ─── DECODERS ─────────────────────────────────────────────────────────────────
# Register map: Little-Endian across registers (word swapped)
# registers[0] = LOW word, registers[1] = HIGH word

def decode_u32(registers):
    return (registers[1] << 16) | registers[0]

def decode_i32(registers):
    raw = (registers[1] << 16) | registers[0]
    return raw - 0x100000000 if raw >= 0x80000000 else raw

def decode_float(registers):
    raw = struct.pack('>HH', registers[1], registers[0])
    return struct.unpack('>f', raw)[0]

def encode_u32(value):
    return [value & 0xFFFF, (value >> 16) & 0xFFFF]

def encode_i32(value):
    if value < 0:
        value = value & 0xFFFFFFFF
    return encode_u32(value)

def decode_string(registers):
    # Device stores one ASCII character per register in the LOW byte (high byte is always 0x00)
    result = ''
    for reg in registers:
        low = reg & 0xFF
        if low == 0:
            break
        result += chr(low)
    return result.strip()

def encode_string(text, num_regs):
    """Encode a string into Modbus registers (one char per register in the low byte, zero-terminated)."""
    regs = []
    for i in range(num_regs):
        low = ord(text[i]) if i < len(text) else 0
        regs.append(low)
    return regs


# ─── COUNTER CONTROL ──────────────────────────────────────────────────────────

def get_state(client):
    r = client.read_holding_registers(address=5000, count=1)
    if r.isError():
        return None
    return {0:'Stopped', 1:'Delay', 2:'Counting', 3:'Hold'}.get(
        r.registers[0], f'Unknown({r.registers[0]})')

def set_params(client):
    sync_counter_clock(client)
    log(f"Writing sampling params: "
        f"delay={DELAY_TIME_S}s sample={SAMPLE_TIME_S}s "
        f"hold={HOLD_TIME_S}s cycles={CYCLES}")
    client.write_registers(address=5003, values=encode_u32(DELAY_TIME_S))
    client.write_registers(address=5005, values=encode_u32(SAMPLE_TIME_S))
    client.write_registers(address=5007, values=encode_u32(HOLD_TIME_S))
    client.write_registers(address=5002, values=[CYCLES])
    time.sleep(0.5)

    # verify readback
    rd = client.read_holding_registers(address=5003, count=2)
    rs = client.read_holding_registers(address=5005, count=2)
    rh = client.read_holding_registers(address=5007, count=2)
    rc = client.read_holding_registers(address=5002, count=1)
    log(f"Verified: delay={decode_u32(rd.registers)}s "
        f"sample={decode_u32(rs.registers)}s "
        f"hold={decode_u32(rh.registers)}s "
        f"cycles={rc.registers[0]}")

def sync_counter_clock(client):
    """Sync the counter's RTC to Pi system time.

    Registers 1016 (Date) and 1027 (Time) are Protected Write (R+PW):
    admin password must be written to reg 1000 first.
    Device Status reg 5001 bit 0x0004 = 'Time of day clock not running'.
    """
    # ── 1. Read Device Status 5001 (log full value for diagnostics) ────────────
    rs = client.read_holding_registers(address=5001, count=1)
    if rs.isError():
        log("sync_counter_clock: cannot read Device Status (reg 5001)", 'WARN')
    else:
        dev_status = rs.registers[0]
        log(f"sync_counter_clock: Device Status 5001 = 0x{dev_status:04X}  "
            f"(clock_not_running={bool(dev_status & 0x0004)}, "
            f"flow_err={bool(dev_status & 0x0001)}, "
            f"laser_err={bool(dev_status & 0x0002)})")
        if dev_status & 0x0004:
            log("Counter RTC hardware not running — cannot set clock via Modbus", 'WARN')
            return

    # ── 2. Read current state of 1016/1027 BEFORE write ───────────────────────
    pre_d = client.read_holding_registers(address=1016, count=11)
    pre_t = client.read_holding_registers(address=1027, count=9)
    pre_date = decode_string(pre_d.registers) if not pre_d.isError() else '?'
    pre_time = decode_string(pre_t.registers) if not pre_t.isError() else '?'
    log(f"sync_counter_clock: clock BEFORE write = '{pre_date}' '{pre_time}'  "
        f"raw_regs_1016={pre_d.registers[:3] if not pre_d.isError() else '?'}")

    now      = datetime.now()
    date_str = now.strftime('%Y-%m-%d')
    time_str = now.strftime('%H:%M:%S')

    try:
        # ── 3. Authenticate: write admin password to register 1000 ─────────────
        pw_regs = encode_string(COUNTER_PASSWORD, 16)
        log(f"sync_counter_clock: writing password to reg 1000  "
            f"(COUNTER_PASSWORD={repr(COUNTER_PASSWORD)}, "
            f"first_reg=0x{pw_regs[0]:04X})")
        client.write_registers(address=1000, values=pw_regs)
        time.sleep(0.2)

        # ── 4. Write date (reg 1016) and time (reg 1027) ───────────────────────
        log(f"sync_counter_clock: writing date '{date_str}' → reg 1016, "
            f"time '{time_str}' → reg 1027")
        client.write_registers(address=1016, values=encode_string(date_str, 11))
        time.sleep(0.2)
        client.write_registers(address=1027, values=encode_string(time_str, 9))
        time.sleep(0.3)

        # ── 5. Read back and compare (with tolerance for timing) ───────────────
        rd = client.read_holding_registers(address=1016, count=11)
        rt = client.read_holding_registers(address=1027, count=9)
        rb_date = decode_string(rd.registers) if not rd.isError() else '?'
        rb_time = decode_string(rt.registers) if not rt.isError() else '?'
        log(f"sync_counter_clock: clock AFTER write = '{rb_date}' '{rb_time}'")

        # Check if sync succeeded (allow ±10 second tolerance for delays)
        sync_ok = False
        if rb_date == date_str:
            # Date matches, check if time is within ±10 seconds
            try:
                sent_dt = datetime.strptime(f"{date_str} {time_str}", '%Y-%m-%d %H:%M:%S')
                read_dt = datetime.strptime(f"{rb_date} {rb_time}", '%Y-%m-%d %H:%M:%S')
                diff = abs((read_dt - sent_dt).total_seconds())

                if diff <= 10:
                    sync_ok = True
                    log(f"Counter clock synced OK: {rb_date} {rb_time} "
                        f"(within {diff:.0f}s of target)")
                else:
                    log(f"Counter clock sync FAILED — time diff {diff:.0f}s exceeds 10s tolerance", 'WARN')
            except ValueError:
                # If we can't parse timestamps, fall back to exact match
                if rb_time == time_str:
                    sync_ok = True
                    log(f"Counter clock synced OK: {date_str} {time_str}")

        if not sync_ok:
            log(f"Counter clock sync FAILED — "
                f"sent '{date_str}' '{time_str}' | "
                f"readback '{rb_date}' '{rb_time}' | "
                f"pre-write was '{pre_date}' '{pre_time}'. "
                f"If readback == pre-write the write was rejected — "
                f"check COUNTER_PASSWORD (currently {repr(COUNTER_PASSWORD)}). "
                f"Find the admin password in the device's Settings menu "
                f"(Communications → Admin Password) and set COUNTER_PASSWORD.", 'WARN')
    except Exception as e:
        log(f"sync_counter_clock: exception: {e}", 'WARN')

def start_sampling(client):
    client.write_registers(address=5000, values=[1])
    time.sleep(1)
    state = get_state(client)
    log(f"Start command sent → state: {state}")
    return state in ('Delay', 'Counting')

def stop_sampling(client):
    client.write_registers(address=5000, values=[0])
    time.sleep(1)
    state = get_state(client)
    log(f"Stop command sent → state: {state}")
    return state == 'Stopped'

def wait_for_complete(client):
    timeout = DELAY_TIME_S + SAMPLE_TIME_S + 30
    deadline = time.time() + timeout
    log(f"Waiting for sample completion (timeout={timeout}s)...")
    while time.time() < deadline:
        state = get_state(client)
        log(f"  State: {state}")
        if state in ('Hold', 'Stopped'):
            log("Sample complete")
            return True
        if state is None:
            log("Lost connection", 'ERROR')
            return False
        time.sleep(5)
    log("Timed out waiting for sample", 'WARN')
    return False


# ─── RECORD READING ───────────────────────────────────────────────────────────

def get_record_count(client):
    r = client.read_holding_registers(address=8000, count=2)
    if r.isError():
        return 0
    return decode_u32(r.registers)

def latch_record(client, record_number):
    client.write_registers(address=8002, values=encode_i32(record_number))
    time.sleep(0.3)

def read_latched_record(client):
    data = {}

    r = client.read_holding_registers(address=9000, count=2)
    if r.isError():
        return None
    rec_num = decode_i32(r.registers)
    if rec_num == -1:
        return None
    data['record_number'] = rec_num

    r = client.read_holding_registers(address=9002, count=11)
    data['date'] = decode_string(r.registers) if not r.isError() else ''

    r = client.read_holding_registers(address=9013, count=9)
    data['time'] = decode_string(r.registers) if not r.isError() else ''

    r = client.read_holding_registers(address=9022, count=21)
    data['location'] = decode_string(r.registers) if not r.isError() else ''

    r = client.read_holding_registers(address=9074, count=2)
    data['sample_duration_s'] = (round(decode_float(r.registers), 2)
                                  if not r.isError() else None)

    r = client.read_holding_registers(address=9076, count=2)
    data['flow_CFM'] = (round(decode_float(r.registers), 4)
                        if not r.isError() else None)

    r = client.read_holding_registers(address=9078, count=1)
    if not r.isError():
        bits = r.registers[0]
        data['laser_ok']        = bool(bits & 0x0001)
        data['flow_ok']         = bool(bits & 0x0002)
        data['temp_ok']         = bool(bits & 0x0004)
        data['rh_ok']           = bool(bits & 0x0008)
        data['timestamp_valid'] = not bool(bits & 0x0080)  # 0x0080 = "Timestamp is invalid"

    r = client.read_holding_registers(address=9079, count=1)
    if not r.isError():
        raw = r.registers[0]
        data['temp_C'] = None if raw >= 998 else round(raw * 0.1, 1)
    else:
        data['temp_C'] = None

    r = client.read_holding_registers(address=9080, count=1)
    if not r.isError():
        raw = r.registers[0]
        data['RH_pct'] = None if raw <= 1 else raw
    else:
        data['RH_pct'] = None

    # 6 channels
    for i in range(6):
        offset = i * 2
        ch     = f'ch{i+1}'

        r = client.read_holding_registers(address=10100 + offset, count=2)
        data[f'{ch}_size_um'] = (round(decode_float(r.registers), 3)
                                  if not r.isError() else None)

        r = client.read_holding_registers(address=10300 + offset, count=2)
        data[f'{ch}_diff_counts'] = (round(decode_float(r.registers), 1)
                                      if not r.isError() else None)

        r = client.read_holding_registers(address=10500 + offset, count=2)
        data[f'{ch}_diff_ft3'] = (round(decode_float(r.registers), 3)
                                   if not r.isError() else None)

        r = client.read_holding_registers(address=10700 + offset, count=2)
        data[f'{ch}_diff_m3'] = (round(decode_float(r.registers), 3)
                                  if not r.isError() else None)

        r = client.read_holding_registers(address=10900 + offset, count=2)
        data[f'{ch}_diff_mass_ugm3'] = (round(decode_float(r.registers), 6)
                                         if not r.isError() else None)

        r = client.read_holding_registers(address=11500 + offset, count=2)
        data[f'{ch}_sum_m3'] = (round(decode_float(r.registers), 3)
                                 if not r.isError() else None)

        r = client.read_holding_registers(address=11700 + offset, count=2)
        data[f'{ch}_pm_ugm3'] = (round(decode_float(r.registers), 6)
                                  if not r.isError() else None)

    return data

def read_live_snapshot(client):
    """Latch current live data (record 0) and return it"""
    latch_record(client, 0)
    data = read_latched_record(client)
    if data:
        data['snapshot_time'] = datetime.now().isoformat()
    return data


# ─── CSV ──────────────────────────────────────────────────────────────────────

def save_to_csv(records, filepath):
    if not records:
        log("No records to save")
        return False
    has_header = os.path.exists(filepath) and os.path.getsize(filepath) > 0
    with open(filepath, 'a', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=records[0].keys())
        if not has_header:
            writer.writeheader()
        writer.writerows(records)
        if LIGHTHOUSE:
            f.flush()
            os.fsync(f.fileno())
    log(f"Saved {len(records)} records → {filepath}")
    return True

def erase_counter(client):
    log("Erasing counter memory...")
    client.write_registers(address=8004, values=[0x9559])
    time.sleep(3)
    remaining = get_record_count(client)
    log(f"Records remaining: {remaining}")
    if remaining == 0:
        from features.data_manager import reset_sync_state
        reset_sync_state(COUNTER_STATE)
        log("Sync state reset to 0 after erase")
    return remaining == 0


# ─── GITHUB PAGES DASHBOARD ───────────────────────────────────────────────────

def generate_dashboard_html(csv_path, output_path, days=30, env_days=8,
                            local=False):
    """
    Read CSV data and generate a self-contained static HTML dashboard.

    Defaults produce the public GitHub Pages dashboard (last 30 days).
    The local-only full-history variant (local_serve.py, noether) passes:
      days=None      — no particle-data cutoff (full archive)
      env_days=None  — no env-snapshot cutoff
      local=True     — extended time-range options (14/30/90 days, All),
                       a LOCAL badge in the header, "Generated" label, and
                       IS_LOCAL=true embedded for the chart JS (enables
                       binning beyond the 24 h window).
    """
    import json

    # ── load chart interaction JS from features/dashboard/ ────────────────────
    # Chart rendering logic lives in a separate file so it can be edited without
    # touching this function. LOCAL uses chart_interactions_local.js with extended features.
    _chart_js_filename = 'chart_interactions_local.js' if local else 'chart_interactions.js'
    _chart_js_path = os.path.join(BASE_DIR, 'features', 'dashboard', _chart_js_filename)
    try:
        with open(_chart_js_path) as _jf:
            _chart_js = _jf.read()
    except OSError as _e:
        log(f"WARNING: could not read {_chart_js_path}: {_e} — dashboard JS may be incomplete", 'WARN')
        _chart_js = f'// {_chart_js_filename} not found'

    # ── read CSV ──────────────────────────────────────────────────────────────
    rows = []
    if os.path.exists(csv_path):
        with open(csv_path, 'r') as f:
            reader = csv.DictReader(f)
            rows = [
                row for row in reader
                if not LIGHTHOUSE or 'sample_key' not in reader.fieldnames or row.get('sample_key')
            ]

    # filter to the last `days` days (None = keep everything) — live.csv is
    # already trimmed; this catches edge cases
    cutoff = (datetime.now() - timedelta(days=days)) if days is not None else None
    recent = []
    for row in rows:
        dt = None
        d = row.get('date', '').strip()
        t = row.get('time', '').strip()
        if d and t:
            try:
                dt = datetime.strptime(f"{d} {t}", '%Y-%m-%d %H:%M:%S')
            except Exception:
                pass
        if dt is None:
            for ts_key in ('sync_time', 'snapshot_time'):
                ts_val = row.get(ts_key, '').strip()
                if ts_val:
                    try:
                        dt = datetime.fromisoformat(ts_val)
                        break
                    except Exception:
                        pass
        # include if timestamp is recent, or if no timestamp at all (unknown age)
        if cutoff is None or dt is None or dt >= cutoff:
            recent.append(row)

    log(f"Dashboard: {len(recent)} records "
        + (f"in last {days} days (cutoff: {cutoff.strftime('%Y-%m-%d %H:%M:%S')})"
           if cutoff is not None else "(full history, no cutoff)"))

    # ── helpers ───────────────────────────────────────────────────────────────
    def sf(val):
        try:
            return float(val) if val not in (None, '', 'None') else None
        except Exception:
            return None

    def latest_val(key):
        for r in reversed(recent):
            v = sf(r.get(key))
            if v is not None:
                return v
        return None

    def latest_bool(key):
        for r in reversed(recent):
            v = r.get(key)
            if v not in (None, '', 'None'):
                return str(v).lower() in ('true', '1', 'yes')
        return None

    def c_to_f(c):
        return round(c * 9/5 + 32, 1) if c is not None else None

    # ── extract data ──────────────────────────────────────────────────────────
    def get_real_ts(r):
        """Return formatted timestamp string if a real one exists, else None."""
        d = r.get('date', '').strip()
        t = r.get('time', '').strip()
        # Trust date/time from counter if they're non-empty strings.
        # The counter's timestamp_valid flag (bit 0x0080) can be incorrectly set
        # even when valid timestamps ARE present — observed on 2026-06-17 when
        # the RTC was running fine but all records had timestamp_valid=False.
        # So we trust the actual date/time strings over the flag.
        if d and t:
            return f"{d} {t}"
        for key in ('sync_time', 'snapshot_time'):
            ts_val = r.get(key, '').strip()
            if ts_val:
                try:
                    return datetime.fromisoformat(ts_val).strftime('%Y-%m-%d %H:%M:%S')
                except Exception:
                    pass
        return None  # no fake fallback — records without real timestamps are excluded from charts

    # ── batch-aware timestamp assignment ─────────────────────────────────────
    # The counter never populates its internal date/time fields; the only
    # timestamp available is sync_time (when the Pi read the record via Modbus).
    #
    # Two modes of syncing:
    #   • Bulk sync  — many records read back-to-back; consecutive sync_times
    #                  are only ~0.35 s apart.  sync_time is meaningless as a
    #                  measurement timestamp; we estimate backward instead.
    #   • Individual — one new record synced right after a sample completes;
    #                  sync_time ≈ actual measurement time (accurate).
    #
    # Detection: if two consecutive records have sync_times within
    # _BULK_THRESHOLD_S of each other, they belong to the same bulk batch.
    # Otherwise each record is an individual sync.
    #
    # For bulk batches: anchor = last record's sync_time, then space all
    # records backward at HOLD_TIME_S intervals (one step per record).
    # For individual records: use sync_time directly.

    _BULK_THRESHOLD_S = 60   # <60 s gap between consecutive sync_times → bulk

    # collect records sorted by record_number
    _all_ts = []
    for r in recent:
        ts = get_real_ts(r)
        try:
            rec_num = int(float(r.get('record_number', 0) or 0))
        except (ValueError, TypeError):
            rec_num = 0
        # parse datetime for gap detection
        _dt = None
        if ts:
            try:
                _dt = datetime.fromisoformat(ts.replace(' ', 'T').split('+')[0])
            except Exception:
                pass
        _all_ts.append((rec_num, r, ts, _dt))
    # Sort by real timestamp, NOT record_number: the counter restarts its record
    # numbers at 1 after an erase, so a record_number sort would interleave the
    # post-erase data with the old session and place new points at the wrong time
    # ("starts from 0"). sync_time/date is wall-clock monotonic across erases;
    # record_number is kept only as a tie-breaker. Records with no parseable
    # timestamp sort last (they're positioned by their assigned anchor later).
    _all_ts.sort(key=lambda x: (x[3] is None, x[3] or datetime.min, x[0]))

    # Only the legacy timestamp estimates need batching.
    _batches = []
    _cur = []
    for item in ([] if LIGHTHOUSE else _all_ts):
        if not _cur:
            _cur.append(item)
        else:
            _prev_dt = next((x[3] for x in reversed(_cur) if x[3] is not None), None)
            _this_dt = item[3]
            if (_prev_dt is not None and _this_dt is not None and
                    (_this_dt - _prev_dt).total_seconds() <= _BULK_THRESHOLD_S):
                _cur.append(item)          # same bulk batch
            else:
                _batches.append(_cur)
                _cur = [item]              # start new batch
    if _cur:
        _batches.append(_cur)

    # assign timestamps batch by batch
    chart_records = []
    timestamps    = []
    for _batch in _batches:
        _n = len(_batch)
        _anchor = next((x[3] for x in reversed(_batch) if x[3] is not None), None) \
                  or datetime.now()
        if _n <= 2:
            # individual sync(s) — sync_time ≈ measurement time
            for _rn, _r, _ts, _dt in _batch:
                timestamps.append(_anchor.strftime('%Y-%m-%d %H:%M:%S')
                                   if _dt is None else _dt.strftime('%Y-%m-%d %H:%M:%S'))
                chart_records.append(_r)
        else:
            # bulk batch — estimate backward from last record's sync_time
            _est_ts = [
                (_anchor - timedelta(seconds=HOLD_TIME_S * (_n - 1 - _i)))
                .strftime('%Y-%m-%d %H:%M:%S')
                for _i in range(_n)
            ]
            timestamps.extend(_est_ts)
            chart_records.extend([x[1] for x in _batch])

    # Step-hold: use real timestamps directly — with line.shape='hv' in Plotly,
    # each measured value is held horizontally until the next measurement arrives.
    # No gap sentinels: a long offline period shows as a flat held line, which
    # correctly represents "last known value" rather than a misleading blank.
    # Sort chronologically so the JS time-range filter (sliceIdx) works correctly.
    if timestamps:
        _paired = sorted(zip(timestamps, chart_records), key=lambda x: x[0])
        _plot_timestamps = [x[0] for x in _paired]
        _plot_records    = [x[1] for x in _paired]
    else:
        _plot_timestamps = timestamps
        _plot_records    = chart_records

    # Wong colorblind-safe palette — identical in dark and light themes.
    # (6 of the 7 Wong colors; yellow #F0E442 omitted: poor contrast on white.)
    ch_colors = ['#0072B2', '#E69F00', '#009E73', '#D55E00', '#56B4E9', '#CC79A7']
    pm_colors = ['#0072B2', '#E69F00', '#009E73', '#D55E00', '#56B4E9', '#CC79A7']

    if LIGHTHOUSE:
        timestamps = [ts for _, _, ts, dt in _all_ts if dt is not None]
        _plot_timestamps = timestamps
        _plot_records = [row for _, row, _, dt in _all_ts if dt is not None]

    ref = recent[0] if recent else {}
    ch_sizes = {}
    for i in range(1, 7):
        sz = sf(ref.get(f'ch{i}_size_um'))
        if sz is None and LIGHTHOUSE:
            sz = CHANNELS_UM[i - 1]
        ch_sizes[i] = f'{sz:.1f}' if sz is not None else str(i)

    def cumulative_at(row, size):
        for i in range(1, 7):
            if sf(row.get(f'ch{i}_size_um')) == size:
                return sf(row.get(f'ch{i}_sum_m3'))
        return None

    iso_05_values = [cumulative_at(row, 0.5) if row is not None else None
                     for row in _plot_records]
    count_column = 'sum_m3' if LIGHTHOUSE else 'diff_m3'

    # Replace zeros with None for log-scale plots (log(0) is undefined)
    ch_counts = {i: [sf(r.get(f'ch{i}_{count_column}')) if r is not None else None
                     for r in _plot_records] for i in range(1, 7)}
    ch_counts = {i: [v if v and v > 0 else None for v in vals]
                 for i, vals in ch_counts.items()}

    ch_pm     = {i: [sf(r.get(f'ch{i}_pm_ugm3')) if r is not None else None
                     for r in _plot_records] for i in range(1, 7)}
    ch_pm     = {i: [v if v and v > 0 else None for v in vals]
                 for i, vals in ch_pm.items()}
    flow_vals = [sf(r.get('flow_CFM')) if r is not None else None for r in _plot_records]

    # ── env snapshot CSV: counter only stores temp/RH in the live reading (record 0),
    #    not in historical records — read ENV_SNAPSHOT_CSV for the env chart/cards ──
    live_cutoff = (datetime.now() - timedelta(days=env_days)) if env_days is not None else None
    live_ts      = []
    live_temp_f  = []
    live_rh_vals = []
    if os.path.exists(ENV_SNAPSHOT_CSV):
        with open(ENV_SNAPSHOT_CSV, 'r') as _lf:
            _raw = csv.reader(_lf)
            _hdr = next(_raw, [])
            # snapshot_time is always the last column regardless of row width.
            # temp_C / RH_pct are at fixed header positions, but an extra
            # timestamp_valid column was added mid-stream to newer rows,
            # shifting every field after rh_ok by 1.  Detect and correct.
            _tc_col = _hdr.index('temp_C') if 'temp_C' in _hdr else None
            _rh_col = _hdr.index('RH_pct') if 'RH_pct' in _hdr else None
            for _row in _raw:
                if not _row:
                    continue
                _ts = _row[-1].strip()   # snapshot_time is always last
                if not _ts:
                    continue
                try:
                    _dt = datetime.fromisoformat(_ts)
                    if live_cutoff is None or _dt >= live_cutoff:
                        _shift = len(_row) - len(_hdr)   # 0 old rows, 1 new rows
                        _tc_raw = _row[_tc_col + _shift] if _tc_col is not None else None
                        _rh_raw = _row[_rh_col + _shift] if _rh_col is not None else None
                        live_ts.append(_dt.strftime('%Y-%m-%d %H:%M:%S'))
                        live_temp_f.append(c_to_f(sf(_tc_raw)))
                        live_rh_vals.append(sf(_rh_raw))
                except Exception:
                    pass

    # ── status strip ──────────────────────────────────────────────────────────
    latest_record = recent[-1] if recent else {}
    lv_temp_c = sf(latest_record.get('temp_C')) if LIGHTHOUSE else latest_val('temp_C')
    _tf_num = c_to_f(lv_temp_c)
    _rh_num = sf(latest_record.get('RH_pct')) if LIGHTHOUSE else latest_val('RH_pct')
    # override env cards with latest live reading if available (live has real values)
    if live_temp_f and not LIGHTHOUSE:
        _ltf = next((v for v in reversed(live_temp_f) if v is not None), None)
        if _ltf is not None:
            _tf_num = _ltf
    if live_rh_vals and not LIGHTHOUSE:
        _lrh = next((v for v in reversed(live_rh_vals) if v is not None), None)
        if _lrh is not None:
            _rh_num = _lrh
    last_temp_f = f'{_tf_num:.1f}' if _tf_num is not None else '—'
    last_rh     = f'{_rh_num:.1f}' if _rh_num is not None else '—'
    lv_flow = latest_val('flow_CFM')
    last_flow = f'{lv_flow:.4f}' if lv_flow is not None else '—'
    last_ts   = timestamps[-1] if timestamps else '—'

    laser_ok = latest_bool('laser_ok')
    flow_ok  = latest_bool('flow_ok')

    # Laser/Flow health flags + last-sample time render as items of the single
    # merged info strip (the old separate status strip was folded into the
    # stats strip to save vertical space on the lab TV). Temp/RH flags were
    # dropped — their live values are status-colored cards already, and the
    # flow VALUE is a card too (only its OK/FAULT flag lives here).
    def _flag_stat(label, ok, extra_cls=''):
        cls = '' if ok is None else 'ok' if ok else 'alert'
        txt = '—' if ok is None else 'OK' if ok else 'FAULT'
        extra = f' {extra_cls}' if extra_cls else ''
        return (
            f'<div class="stat-item{extra}">'
            f'<span class="stat-k">{label}</span>'
            f'<span class="stat-v {cls}">{txt}</span>'
            f'</div>'
        )

    flag_stats_html = (
        _flag_stat('Laser status', laser_ok, extra_cls='stat-narrow') +
        _flag_stat('Flow status',  flow_ok,  extra_cls='stat-narrow') +
        f'<div class="stat-item"><span class="stat-k">Last sample</span>'
        f'<span class="stat-v">{last_ts}</span></div>'
    )

    # Card colors follow status (user rule: red = bad, orange = approaching bad,
    # green = good). Temp is bad outside 32–110 °F, RH outside 30–70 %; within
    # ENV_WARN_MARGIN of a limit counts as "approaching" → orange.
    ENV_WARN_MARGIN = 5.0   # °F and % RH

    def _band_cls(v, lo, hi):
        if v is None:
            return 'status-mute'
        if v < lo or v > hi:
            return 'status-fault'
        if v < lo + ENV_WARN_MARGIN or v > hi - ENV_WARN_MARGIN:
            return 'status-warn'
        return 'status-ok'

    _temp_card_cls = _band_cls(_tf_num, 32.0, 110.0)
    _rh_card_cls   = _band_cls(_rh_num, 30.0, 70.0)

    def _status_card(lab, val, unit, cls):
        return (f'<div class="card {cls}" style="border-top:3px solid currentColor">'
                f'<div class="card-label">{lab}</div>'
                f'<span class="card-val">{val}</span>'
                f'<span class="card-unit">{unit}</span></div>')

    _flow_card_cls = ('status-mute' if flow_ok is None
                      else 'status-ok' if flow_ok else 'status-fault')
    env_cards_html = (
        _status_card('Current Temp',     last_temp_f, '°F',  _temp_card_cls) +
        _status_card('Current Humidity', last_rh,     '%',   _rh_card_cls) +
        _status_card('Flow Rate',   last_flow,   'CFM', _flow_card_cls)
    )

    # ── pre-serialise all JS data (avoids f-string brace escaping) ────────────
    from features.dashboard.plot_builder import build_series_traces
    ts_js            = json.dumps(_plot_timestamps)
    counts_traces_js = json.dumps(build_series_traces(
        _plot_timestamps,
        [ch_counts[i] for i in range(1, 7)],
        [f'\u2265{ch_sizes[i]}\u00b5m' for i in range(1, 7)],
        [ch_colors[i-1] for i in range(1, 7)],
    ))
    pm_traces_js = json.dumps(build_series_traces(
        _plot_timestamps,
        [ch_pm[i] for i in range(1, 7)],
        [f'PM\u2265{ch_sizes[i]}\u00b5m' for i in range(1, 7)],
        [pm_colors[i-1] for i in range(1, 7)],
    ))
    ch1_counts_js = json.dumps(ch_counts[1])
    ch2_pm_js     = json.dumps(ch_pm[2])
    ch1_lbl       = '0.5' if LIGHTHOUSE else '0.3'
    live_ts_js    = json.dumps(live_ts)
    temp_f_js     = json.dumps(live_temp_f)
    rh_js         = json.dumps(live_rh_vals)

    # ISO 14644-1:2015 concentration limits (counts/m³) for the 0.5 µm channel.
    # These are added as reference lines on the particle count chart so the
    # measured concentrations can be compared directly to the standard.
    # Colors match the \u22650.5 \u00b5m channel trace (#2ecc71 = ch2) since all limits
    # are defined at that size. The line of the CURRENT ISO class is bolded
    # later (after the class is computed), so the right-side labels show at a
    # glance which level the room is in right now.
    _iso_ref_lines = [
        {'y': 3520,     'label': 'ISO\u00a05',  'color': '#81c784', 'width': 1.5, 'dash': 'dash', 'bold': False},
        {'y': 35200,    'label': 'ISO\u00a06',  'color': '#2ecc71', 'width': 1.5, 'dash': 'dash', 'bold': False},
        {'y': 352000,   'label': 'ISO\u00a07',  'color': '#27ae60', 'width': 1.5, 'dash': 'dash', 'bold': False},
        {'y': 3520000,  'label': 'ISO\u00a08',  'color': '#1e8449', 'width': 1.5, 'dash': 'dash', 'bold': False},
        {'y': 35200000, 'label': 'ISO\u00a09',  'color': '#115f2e', 'width': 1.5, 'dash': 'dash', 'bold': False},
    ]

    updated = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    # ── time-range dropdown options ───────────────────────────────────────────
    # The local (noether-only) dashboard gets extended ranges over the full
    # archive; value is the window in minutes, 0 = no cutoff ("All data" —
    # sliceIdxForArray() in chart_interactions.js treats 0 as "from start").
    if local:
        # Local version: cleaner progression up to 7 days, then All/Custom
        _ranges = [
            (30, 'Last 30 min'),
            (60, 'Last 1 hr'),
            (360, 'Last 6 hr'),
            (1440, 'Last 24 hr'),
            (2880, 'Last 2 days'),
            (4320, 'Last 3 days'),
            (10080, 'Last 7 days'),
            (0, 'All data'),
            (-1, 'Custom...'),
        ]
    else:
        # Public version: includes intermediate steps (2hr, 3hr, 12hr)
        _ranges = [
            (30, 'Last 30 min'), (60, 'Last 1 hr'), (120, 'Last 2 hr'),
            (180, 'Last 3 hr'), (360, 'Last 6 hr'), (720, 'Last 12 hr'),
            (1440, 'Last 24 hr'), (2880, 'Last 2 days'), (4320, 'Last 3 days'),
            (10080, 'Last 7 days'),
        ]
    range_options_html = ''.join(
        f'<option value="{v}"{" selected" if v == 1440 else ""}>{lab}</option>'
        for v, lab in _ranges)

    updated_label    = 'Generated' if local else 'Last Data Updated'
    local_badge_html = '<span class="local-badge">LOCAL</span>' if local else ''
    is_local_js      = 'true' if local else 'false'
    # Public dashboard fits the whole display in one viewport (TV mode);
    # the local full-history dashboard keeps the scrolling layout.
    body_cls         = '' if local else ' class="fit"'
    # PM mass chart is local-only — removed from the public dashboard so
    # everything fits on the lab monitor without scrolling.
    pm_panel_html    = (
        '<div class="chart-panel">\n'
        '  <div class="chart-title">PM Mass Concentration Over Time '
        '&nbsp;(<span class="u">&#956;g / m&#179;</span>)</div>\n'
        '  <div id="chart-pm" style="height:300px"></div>\n'
        '</div>'
    ) if local else ''
    if local and LIGHTHOUSE:
        pm_panel_html = '<div class="chart-panel">PM mass unavailable for Lighthouse 5016</div>'

    # Custom time range modal (local only)
    custom_range_modal_html = '''
    <!-- Custom Time Range Modal (LOCAL ONLY) -->
    <div id="custom-range-modal" style="display:none; position:fixed; top:0; left:0; right:0; bottom:0;
         background:rgba(0,0,0,0.7); z-index:9999; align-items:center; justify-content:center;">
      <div style="background:var(--bg-card); border:1px solid var(--border-color); border-radius:8px;
           padding:24px 28px; max-width:400px; box-shadow:0 8px 24px rgba(0,0,0,0.5);">
        <h3 style="margin:0 0 16px; color:var(--text-primary); font-size:18px;">Custom Time Range</h3>
        <div style="margin-bottom:16px;">
          <label style="display:block; margin-bottom:6px; color:var(--text-secondary); font-size:13px;">
            Show last:
          </label>
          <div style="display:flex; gap:8px; align-items:center;">
            <input type="number" id="custom-range-value" min="1" max="365" value="3"
                   style="flex:1; padding:8px 12px; background:var(--bg-primary); border:1px solid var(--border-color);
                   border-radius:5px; color:var(--text-primary); font-size:14px;" />
            <select id="custom-range-unit"
                    style="flex:1; padding:8px 12px; background:var(--bg-primary); border:1px solid var(--border-color);
                    border-radius:5px; color:var(--text-primary); font-size:14px;">
              <option value="60">minutes</option>
              <option value="3600">hours</option>
              <option value="86400" selected>days</option>
            </select>
          </div>
          <div style="margin-top:8px; color:var(--text-secondary); font-size:12px; font-style:italic;">
            Example: "3 days" or "12 hours"
          </div>
        </div>
        <div id="custom-range-error" style="display:none; color:#f87171; font-size:13px; margin-bottom:12px;">
        </div>
        <div style="display:flex; gap:10px; justify-content:flex-end;">
          <button id="custom-range-cancel"
                  style="padding:8px 16px; background:var(--bg-card-alt); border:1px solid var(--border-color);
                  border-radius:5px; color:var(--text-primary); cursor:pointer; font-size:14px;">
            Cancel
          </button>
          <button id="custom-range-apply"
                  style="padding:8px 16px; background:#0969da; border:1px solid #0969da;
                  border-radius:5px; color:#ffffff; cursor:pointer; font-size:14px; font-weight:500;">
            Apply
          </button>
        </div>
      </div>
    </div>
    ''' if local else ''

    # ── ISO 14644-1:2015 classification ───────────────────────────────────────
    # Keyed by (class, size_um) → max cumulative particles/m³. Intermediate
    # instrument sizes within 0.1–5 µm use Annex E's permitted concentration
    # formula. ISO 7–9 have no ≥0.3 µm limit, so that channel cannot disqualify
    # them; channels above 5 µm are outside this classification table.
    _ISO_FULL = {
        (3, 0.3): 102,       (3, 0.5): 35,        (3, 1.0): 8,
        (4, 0.3): 1020,      (4, 0.5): 352,        (4, 1.0): 83,
        (5, 0.3): 10200,     (5, 0.5): 3520,       (5, 1.0): 832,     (5, 5.0): 29,
        (6, 0.3): 102000,    (6, 0.5): 35200,      (6, 1.0): 8320,    (6, 5.0): 293,
        (7,       0.5): 352000,    (7, 1.0): 83200,    (7, 5.0): 2930,
        (8,       0.5): 3520000,   (8, 1.0): 832000,   (8, 5.0): 29300,
        (9,       0.5): 35200000,  (9, 1.0): 8320000,  (9, 5.0): 293000,
    }
    def _iso_limit(cls, size_um):
        """Return the cumulative ISO limit for a channel, or None if N/A."""
        size = round(float(size_um), 1)
        explicit = _ISO_FULL.get((cls, size))
        if explicit is not None:
            return explicit
        # Annex E formula applies to intermediate sizes not listed in Table 1.
        # Do not infer limits for a listed size that has no limit for this class.
        if 0.1 < size <= 5.0 and size not in (0.2, 0.3, 0.5, 1.0, 5.0):
            return round((10 ** cls) * (0.1 / size) ** 2.08)
        return None

    def _iso_tier_cls(grade):
        if grade is None:
            return 'iso-tier-na'
        if grade <= 4:
            return 'iso-tier-green'
        if grade <= 6:
            return 'iso-tier-lightgreen'
        if grade == 7:
            return 'iso-tier-yellow'
        if grade == 8:
            return 'iso-tier-orange'
        return 'iso-tier-red'

    _latest_rec = next((r for r in reversed(recent)), None)
    _iso_class = None
    _iso_channel_cards = []
    _iso_grade_by_size = {}
    _measured = []
    if _latest_rec:
        # Compare cumulative concentrations (particles ≥ threshold) for every
        # channel that has a limit at the candidate ISO class.
        for _ci in range(1, 7):
            try:
                _sz = round(float(ch_sizes.get(_ci, '')), 1)
            except (ValueError, TypeError):
                continue
            _conc = sf(_latest_rec.get(f'ch{_ci}_sum_m3'))
            if _conc is not None:
                _measured.append((_ci, _sz, _conc))

        for _ci, _sz, _conc in _measured:
            _channel_grade = next((c for c in range(3, 10)
                                   if _iso_limit(c, _sz) is not None
                                   and _conc <= _iso_limit(c, _sz)), None)
            _iso_grade_by_size[_sz] = _channel_grade
            _size_label = f'{_sz:g}'
            _value_label = (f'ISO&nbsp;{_channel_grade}'
                            if _channel_grade is not None else 'N/A')
            _iso_channel_cards.append(
                f'<div class="iso-channel-card {_iso_tier_cls(_channel_grade)}">'
                f'<span class="iso-channel-label">&ge;{_size_label} '
                f'<span class="u">&micro;m</span>:</span>'
                f'<span class="iso-channel-value">{_value_label}</span></div>')

        # The overall badge is the worst (highest number) class required by
        # all applicable channels: all of them must pass a candidate class.
        for _cls in range(3, 10):
            _applicable = [(_conc, _iso_limit(_cls, _sz))
                           for _ci, _sz, _conc in _measured
                           if _iso_limit(_cls, _sz) is not None]
            if _applicable and all(_conc <= _limit
                                   for _conc, _limit in _applicable):
                _iso_class = _cls
                break

    _iso_cls = _iso_tier_cls(_iso_class)
    _iso_label = f'ISO&nbsp;{_iso_class}' if _iso_class is not None else 'ISO —'

    # Bold the chart reference line of the CURRENT ISO class so the right-side
    # labels show at a glance which level the room is in right now.
    for _l in _iso_ref_lines:
        _l['bold']  = (_iso_class is not None
                       and _l['label'] == f'ISO\u00a0{_iso_class}')
        _l['width'] = 2.5 if _l['bold'] else 1.5
    iso_lines_js = json.dumps(_iso_ref_lines)

    # ── notification center ────────────────────────────────────────────────────
    # Env thresholds match the status-card bands (red outside, orange within
    # ENV_WARN_MARGIN of a limit). NOTE: features/alerts/alerts.py email
    # thresholds are wider (RH 20-90, temp 33-120 °F) and unchanged.
    # Tent target is ISO 8. ISO 14644-1 defines no 0.3 µm limit for ISO 7-9,
    # so the 0.3 µm threshold uses the class formula 10^N x (0.1/D)^2.08:
    # ISO 8 equivalent at 0.3 µm ~= 10,200,000 /m³ (cumulative).
    _N_RH_LOW   = 30.0;  _N_RH_HIGH   = 70.0
    _N_TF_LOW   = 32.0;  _N_TF_HIGH   = 110.0
    _N_P_HIGH   = 10_200_000

    # Read alert state written by alerts.py (if it exists)
    _alert_state = {}
    _alert_state_dir = os.path.dirname(LIVE_CSV) if LIGHTHOUSE else DATA_DIR
    _alert_state_path = os.path.join(_alert_state_dir, 'alert_state.json')
    if os.path.exists(_alert_state_path):
        try:
            with open(_alert_state_path) as _af:
                _alert_state = json.load(_af)
        except Exception:
            pass

    _notif_rows = []

    # 1. Last sample time — warn if stale >1 hr, alert if very stale >6 hr
    _last_ts_str = get_real_ts(_latest_rec) if _latest_rec else None
    if _last_ts_str:
        try:
            _last_dt   = datetime.fromisoformat(_last_ts_str.replace(' ', 'T'))
            _ago_s     = int((datetime.now() - _last_dt).total_seconds())
            _ago_label = (f'{_ago_s // 60} min ago' if _ago_s < 3600
                          else f'{_ago_s // 3600} hr {(_ago_s % 3600) // 60} min ago' if _ago_s < 86400
                          else f'{_ago_s // 86400} day(s) ago')
            _stale_lvl = 'alert' if _ago_s > 21600 else 'warn' if _ago_s > 3600 else 'info'
            _notif_rows.append((_stale_lvl,
                f'● Last sample: {_last_ts_str} ({_ago_label})'))
        except Exception:
            _notif_rows.append(('info', f'● Last sample: {_last_ts_str}'))
    else:
        _notif_rows.append(('alert', '▲ Last sample: unknown — no data received'))

    # 2. ISO classification — tent target is ISO 8: at or better than ISO 8 is
    #    nominal, ISO 9 (or unclassifiable) is the problem state.
    if _iso_class is not None:
        if _iso_class <= 7:
            _notif_rows.append(('ok',
                f'● ISO class: ISO {_iso_class} — within ISO 8 target'))
        elif _iso_class == 8:
            _notif_rows.append(('warn',
                '▲ ISO class: ISO 8 — at the ISO 8 target limit'))
        else:
            _notif_rows.append(('alert',
                f'▲ ISO class: ISO {_iso_class} — WORSE than ISO 8 target'))
    else:
        _notif_rows.append(('alert',
            '▲ ISO class: unclassifiable — particle count off-scale'))

    # 3. >=0.5 um CUMULATIVE concentration vs ISO 8 limit (3,520,000 /m3).
    #    ISO limits are defined on cumulative (>= size) counts, so use
    #    the size's cumulative concentration.
    _p05_now = cumulative_at(_latest_rec, 0.5) if _latest_rec else None
    if _p05_now is not None:
        if _p05_now > 3520000:
            _notif_rows.append(('alert',
                f'▲ ≥0.5µm {_p05_now:,.0f}/m³ — exceeds ISO 8 (3 520 000)'))
        elif _p05_now > 352000:
            _notif_rows.append(('warn',
                f'▲ ≥0.5µm {_p05_now:,.0f}/m³ — above ISO 7 (352 000), nearing ISO 8 limit'))
        else:
            _notif_rows.append(('ok',
                f'● ≥0.5µm {_p05_now:,.0f}/m³ — within ISO 8'))
    else:
        _notif_rows.append(('mute', '○ ≥0.5µm: no data'))

    # 4. >=0.3 um CUMULATIVE concentration. ISO 7-9 define no 0.3 µm limit,
    #    so compare against the ISO 8 EQUIVALENT from the class formula
    #    (~10,200,000 /m3 = _N_P_HIGH); warn above the ISO 7 equivalent.
    # ISO 7-9 define no 0.3 µm limit, so a high 0.3 µm count cannot put the
    # room "at ISO 8" — only flag it once it exceeds the ISO 8 equivalent.
    _p_now = cumulative_at(_latest_rec, 0.3) if _latest_rec else None
    if _p_now is not None:
        if _p_now > _N_P_HIGH:
            _notif_rows.append(('alert',
                f'▲ ≥0.3µm {_p_now:,.0f}/m³ — exceeds ISO 8 equiv. (10 200 000)'))
        else:
            _notif_rows.append(('ok',
                f'● ≥0.3µm {_p_now:,.0f}/m³ — within ISO 8 equiv.'))
    elif not LIGHTHOUSE:
        _notif_rows.append(('mute', '○ ≥0.3µm: no data'))

    # 5. Sensor health: laser and flow
    for _sn, _sok in [('Laser', laser_ok), ('Flow sensor', flow_ok)]:
        if _sok is True:
            _notif_rows.append(('ok',    f'● {_sn}: OK'))
        elif _sok is False:
            _notif_rows.append(('alert', f'▲ {_sn}: FAULT — check instrument'))
        else:
            _notif_rows.append(('mute',  f'○ {_sn}: no data'))

    # 6. Relative humidity
    _rh_now = sf(_latest_rec.get('RH_pct')) if _latest_rec else None
    if _rh_now is not None:
        if _rh_now < _N_RH_LOW:
            _notif_rows.append(('alert',
                f'▲ RH {_rh_now:.0f}% — below {_N_RH_LOW:.0f}% (static discharge risk)'))
        elif _rh_now > _N_RH_HIGH:
            _notif_rows.append(('alert',
                f'▲ RH {_rh_now:.0f}% — above {_N_RH_HIGH:.0f}% (condensation risk)'))
        elif (_rh_now < _N_RH_LOW + ENV_WARN_MARGIN
              or _rh_now > _N_RH_HIGH - ENV_WARN_MARGIN):
            _notif_rows.append(('warn',
                f'▲ RH {_rh_now:.0f}% — nearing the {_N_RH_LOW:.0f}–{_N_RH_HIGH:.0f}% limits'))
        else:
            _notif_rows.append(('ok',
                f'● RH {_rh_now:.0f}% — nominal'))
    else:
        _notif_rows.append(('mute', '○ RH: no sensor data'))

    # 7. Temperature
    _tc_now = sf(_latest_rec.get('temp_C')) if _latest_rec else None
    if _tc_now is not None and _tc_now > 0:
        _tf_now = round(_tc_now * 9/5 + 32, 1)
        if _tf_now < _N_TF_LOW:
            _notif_rows.append(('alert',
                f'▲ Temp {_tc_now:.1f}°C / {_tf_now:.0f}°F — below {_N_TF_LOW:.0f}°F threshold'))
        elif _tf_now > _N_TF_HIGH:
            _notif_rows.append(('alert',
                f'▲ Temp {_tc_now:.1f}°C / {_tf_now:.0f}°F — above {_N_TF_HIGH:.0f}°F threshold'))
        elif (_tf_now < _N_TF_LOW + ENV_WARN_MARGIN
              or _tf_now > _N_TF_HIGH - ENV_WARN_MARGIN):
            _notif_rows.append(('warn',
                f'▲ Temp {_tc_now:.1f}°C / {_tf_now:.0f}°F — nearing the {_N_TF_LOW:.0f}–{_N_TF_HIGH:.0f}°F limits'))
        else:
            _notif_rows.append(('ok',
                f'● Temp {_tc_now:.1f}°C / {_tf_now:.0f}°F — nominal'))
    else:
        _notif_rows.append(('mute', '○ Temp: no sensor data'))

    # 8. Recent emails from alert_state.json (sent within last 24 hr)
    _alert_labels = {
        'rh_low':          'Low humidity',
        'rh_high':         'High humidity',
        'temp_low':        'Low temperature',
        'temp_high':       'High temperature',
        'particle_high':   'High particle count',
        'counter_offline': 'Counter offline',
    }
    _email_cutoff = datetime.now() - timedelta(hours=24)
    _email_sent   = False
    for _ak, _ats in _alert_state.items():
        try:
            _adt = datetime.fromisoformat(_ats)
            if _adt >= _email_cutoff:
                _notif_rows.append(('email',
                    f'✉ Email sent: {_alert_labels.get(_ak, _ak)} '
                    f'at {_adt.strftime("%H:%M")}'))
                _email_sent = True
        except Exception:
            pass
    if not _email_sent:
        _notif_rows.append(('mute', '○ No alerts emailed in last 24 hr'))

    # Stable alert keys prevent a changing reading or age label from sounding
    # repeatedly while the same underlying alert remains active.
    _alert_key_prefixes = (
        ('Last sample', 'last_sample'), ('ISO class', 'iso_class'),
        ('≥0.5µm', 'particle_05'), ('≥0.3µm', 'particle_03'),
        ('Laser', 'laser_fault'), ('Flow sensor', 'flow_fault'),
        ('RH ', 'humidity'), ('Temp ', 'temperature'),
    )
    _active_alert_keys = sorted({
        key for severity, message in _notif_rows if severity == 'alert'
        for prefix, key in _alert_key_prefixes
        if message.lstrip('▲●○ ').startswith(prefix)
    })

    # Build HTML rows
    _css_map = {'ok': 'ni-ok', 'warn': 'ni-warn', 'alert': 'ni-alert',
                'email': 'ni-email', 'info': 'ni-info', 'mute': 'ni-mute'}
    # Dot color follows the worst severity: red = alert, orange = warn, green = ok
    if any(s == 'alert' for s, _ in _notif_rows):
        _dot_html = ' <span class="status-dot status-fault"></span>'
    elif any(s == 'warn' for s, _ in _notif_rows):
        _dot_html = ' <span class="status-dot status-warn"></span>'
    else:
        _dot_html = ' <span class="status-dot status-ok"></span>'
    notif_panel_html = (
        '<div class="notif-wrap">'
        f'<button class="notif-btn" onclick="document.getElementById(\'notif-drop\').classList.toggle(\'open\')">'
        f'\u2299\u00a0ALERTS{_dot_html}</button>'
        '<button id="sound-toggle" class="sound-toggle" type="button" '
        'aria-pressed="false" title="Enable audible alerts">Sound off</button>'
        '<div class="notif-drop" id="notif-drop">'
        '<div class="notif-hdr">\u2299\u00a0SYSTEM\u00a0STATUS</div>'
        + ''.join(
            f'<div class="notif-row {_css_map.get(s, "ni-mute")}">{msg}</div>'
            for s, msg in _notif_rows)
        + '</div></div>'
    )

    # ── counts/m³ row with the ISO class indicator on its right ──────────────
    # Cumulative (≥ size) concentrations from the latest sample, plus the big
    # ISO 14644-1 numeral. ISO colors follow the class palette in the dashboard
    # legend; environmental cards retain their separate operating bands.
    def _count_card(label, conc, cls):
        val = f'{conc:,.0f}' if conc is not None else '&mdash;'
        return (
            f'<div class="card {cls}" style="border-top:3px solid currentColor">'
            f'<div class="card-label">{label}</div>'
            f'<span class="card-val">{val}</span>'
            f'<span class="card-unit">counts / m&sup3;</span>'
            f'</div>'
        )

    secondary_size = 0.7 if LIGHTHOUSE else 0.3
    secondary_count = cumulative_at(_latest_rec, secondary_size) if _latest_rec else None
    _p05_cls = _iso_tier_cls(_iso_grade_by_size.get(0.5))
    _secondary_cls = _iso_tier_cls(_iso_grade_by_size.get(secondary_size))
    count_cards_html = (
        _count_card(
            'Latest &#8805;0.5 <span class="u">&micro;m</span>',
            _p05_now,
            _p05_cls
        ) +
        _count_card(
            f'Latest &#8805;{secondary_size:.1f} <span class="u">&micro;m</span>',
            secondary_count,
            _secondary_cls
        )
    )
    iso_class_card_html = (
        f'<div class="card iso-card {_iso_cls}">'
        f'<div class="card-label">Current ISO Class</div>'
        f'<span class="iso-card-val">{_iso_label}</span>'
        f'</div>'
    )
    iso_channel_cards_html = (
        '<div class="iso-channel-grid">' + ''.join(_iso_channel_cards) + '</div>'
        if _iso_channel_cards else
        '<div class="iso-channel-grid"><div class="iso-channel-card iso-tier-na">'
        '<span class="iso-channel-label">Channel status:</span>'
        '<span class="iso-channel-value">N/A</span></div></div>'
    )

    # ── connection banner ─────────────────────────────────────────────────────
    if _counter_online:
        conn_banner = ''
    else:
        last_seen_str = (_last_seen.strftime('%Y-%m-%d %H:%M:%S')
                         if _last_seen else 'unknown')
        conn_banner = (
            '<div style="background:#7f1d1d;border:1px solid #991b1b;'
            'color:#fca5a5;border-radius:6px;padding:10px 16px;'
            'margin-bottom:16px;font-size:13px;">'
            f'&#9888; Particle counter OFFLINE &mdash; '
            f'last connected: {last_seen_str} &mdash; '
            'Showing last recorded data.</div>'
        )

    # ── HTML ──────────────────────────────────────────────────────────────────
    instrument_name = 'Lighthouse Handheld 5016' if LIGHTHOUSE else 'Particles Plus 7301 (TBD)'
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<script>
/* no-flash theme bootstrap — must run synchronously before any render */
(function() {{
  var t = localStorage.getItem('wlc-theme');
  if (!t) t = window.matchMedia('(prefers-color-scheme: light)').matches
               ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', t);
}})();
</script>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<meta http-equiv="refresh" content="1800">
<title>IU CRP Assembly Site {'Slow Control' if local else 'Dashboard'}</title>
<script src="https://cdn.plot.ly/plotly-2.27.0.min.js"></script>
<style>
  /* ── theme variables — dark (default) ─────────────────────────────────── */
  :root {{
    --bg-primary:        #0d1117;
    --bg-card:           #161b22;
    --bg-card-alt:       #1c2128;
    --bg-header:         #0d1117;
    --border-color:      #30363d;
    --text-primary:      #e6edf3;
    --text-secondary:    #8b949e;
    --text-accent:       #58a6ff;
    --accent-iu:         #990000;
    --accent-iu-light:   #B31B1B;
    --status-ok:         #3fb950;
    --status-warn:       #db6d28;
    --status-fault:      #f85149;
    --status-info:       #58a6ff;
    --iso-green:         #3fb950;
    --iso-lightgreen:    #9ccc65;
    --iso-yellow:        #f2cc60;
    --iso-orange:        #f0883e;
    --iso-red:           #f85149;
    --plot-bg:           #0d1117;
    --plot-grid:         #21262d;
    --card-shadow:       0 1px 3px rgba(0,0,0,0.4);
  }}
  /* ── theme variables — light ──────────────────────────────────────────── */
  [data-theme="light"] {{
    --bg-primary:        #f6f8fa;
    --bg-card:           #ffffff;
    --bg-card-alt:       #f0f3f6;
    --bg-header:         #990000;
    --border-color:      #d0d7de;
    --text-primary:      #1f2328;
    --text-secondary:    #656d76;
    --text-accent:       #0969da;
    --accent-iu:         #990000;
    --accent-iu-light:   #B31B1B;
    --status-ok:         #1a7f37;
    --status-warn:       #bc4c00;
    --status-fault:      #cf222e;
    --status-info:       #0969da;
    --iso-green:         #1a7f37;
    --iso-lightgreen:    #75a843;
    --iso-yellow:        #9a6700;
    --iso-orange:        #bc4c00;
    --iso-red:           #cf222e;
    --plot-bg:           #ffffff;
    --plot-grid:         #e8ecf0;
    --card-shadow:       0 1px 3px rgba(0,0,0,0.08), 0 0 0 1px rgba(0,0,0,0.04);
  }}
  *, *::before, *::after {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: var(--bg-primary);
    color: var(--text-primary);
    font-family: Arial, "Helvetica Neue", Helvetica, sans-serif;
    padding: 20px 28px 40px;
    min-height: 100vh;
    transition: background-color 0.2s ease, color 0.2s ease;
  }}
  /* Chromium scrollbar matches the theme */
  ::-webkit-scrollbar {{ width: 8px; }}
  ::-webkit-scrollbar-track {{ background: var(--bg-primary); }}
  ::-webkit-scrollbar-thumb {{ background: var(--border-color); border-radius: 4px; }}
  ::-webkit-scrollbar-thumb:hover {{ background: var(--text-secondary); }}
  /* ── header bar — IU Crimson in BOTH themes ───────────────────────────── */
  .header {{
    background: var(--accent-iu);
    margin: -20px -28px 16px;
    padding: 12px 36px 12px 16px;
    min-height: 72px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
    border-bottom: 1px solid var(--border-color);
    transition: border-color 0.2s ease;
  }}

  .iu-logo {{
    height: 80px;
    width: auto;
    flex-shrink: 0;
  }}

  .header-left {{
    display: flex;
    align-items: center;
    gap: 6px;
  }}

  .header h1 {{
    color: #ffffff;
    font-family: Arial, "Helvetica Neue", Helvetica, sans-serif;
    font-size: 30px;
    letter-spacing: 0.1em;
    font-weight: 600;
    margin-bottom: 5px;
    line-height: 1.15;
  }}

  .header .sub {{
    color: rgba(255,255,255,0.85);
    font-family: Arial, "Helvetica Neue", Helvetica, sans-serif;
    font-style: italic;
    font-size: 18px;
    letter-spacing: 0.06em;
  }}

  .header .sub .sub-sep {{
    color: rgba(255,255,255,0.45);
    font-style: normal;
    margin: 0 10px;
  }}

  /* badge shown only on the noether-local full-history dashboard */
  .local-badge {{
    display: inline-block; vertical-align: middle; margin-left: 14px;
    font-family: inherit;
    font-size: 10px; font-weight: bold; letter-spacing: 2.5px;
    color: #ffd75f; border: 1px solid rgba(255,215,95,0.65);
    border-radius: 4px; padding: 3px 9px 2px;
  }}
  .theme-toggle {{
    background: transparent;
    border: 1px solid rgba(255,255,255,0.45);
    color: #ffffff;
    border-radius: 20px;
    padding: 4px 14px;
    font-size: 0.82rem;
    font-family: inherit;
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.15s, border-color 0.15s;
  }}
  .theme-toggle:hover {{ background: rgba(255,255,255,0.14); border-color: rgba(255,255,255,0.75); }}
  /* label swap is pure CSS — no wrong-label flash on load */
  .theme-toggle .tt-dark {{ display: none; }}
  [data-theme="light"] .theme-toggle .tt-light {{ display: none; }}
  [data-theme="light"] .theme-toggle .tt-dark {{ display: inline; }}
  .controls {{
    display: flex; gap: 16px; align-items: flex-end;
    flex-wrap: wrap; margin-bottom: 14px;
  }}
  /* controls cluster lives inside the blue header — labels/text go light */
  .header .controls {{ margin-bottom: 0; gap: 9px; justify-content: flex-end; align-items: center; }}
  .header .ctrl-group label {{ color: rgba(255,255,255,0.75); }}
  .header .controls select {{ min-width: 0; }}
  .header .updated {{
  color: rgba(255,255,255,0.88);
  font-size: 18px;
  font-weight: 500;
  display: flex;
  align-items: center;
  padding-bottom: 0;
}}
  .header .theme-toggle {{ align-self: flex-end; margin-bottom: 2px; }}
  .ctrl-group label {{
    display: block; font-size: 14px; color: var(--text-secondary);
    letter-spacing: 1px; text-transform: uppercase; margin-bottom: 4px;
  }}
  select {{
    background: var(--bg-card); color: var(--text-primary);
    border: 1px solid var(--border-color);
    border-radius: 5px; padding: 6px 10px; font-size: 13px;
    font-family: inherit; cursor: pointer; min-width: 180px;
    transition: background-color 0.2s ease, border-color 0.2s ease, color 0.2s ease;
  }}
  select:focus {{ outline: none; border-color: var(--accent-iu-light); }}
  .updated {{ font-size: 11px; color: var(--text-secondary); align-self: flex-end; padding-bottom: 6px; }}
  /* ── status indicator classes (Part 6) ────────────────────────────────── */
  .status-ok    {{ color: var(--status-ok); }}
  .status-warn  {{ color: var(--status-warn); }}
  .status-fault {{ color: var(--status-fault); }}
  .status-info  {{ color: var(--status-info); }}
  .status-mute  {{ color: var(--text-secondary); }}
  .iso-tier-green {{ color: var(--iso-green); }}
  .iso-tier-lightgreen {{ color: var(--iso-lightgreen); }}
  .iso-tier-yellow {{ color: var(--iso-yellow); }}
  .iso-tier-orange {{ color: var(--iso-orange); }}
  .iso-tier-red {{ color: var(--iso-red); }}
  .iso-tier-na {{ color: var(--text-secondary); }}
  /* unit glyphs inside uppercased labels — CSS uppercase turns µ into Greek
     capital Mu (renders as "M"), so units opt out of the transform */
  .u {{ text-transform: none; }}
  /* ── shared card/panel chrome ─────────────────────────────────────────── */
  .cards .card, .chart-panel, .stats-strip {{
    background: var(--bg-card);
    border: 1px solid var(--border-color);
    box-shadow: var(--card-shadow);
    transition: background-color 0.2s ease, border-color 0.2s ease,
                box-shadow 0.2s ease, color 0.2s ease;
  }}
  .cards {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: stretch; margin-bottom: 12px; }}
  .card {{
    flex: 1 1 132px; min-width: 108px;
    border-radius: 7px; padding: 8px 10px;
  }}
  .card .card-label {{
    font-size: 14px; color: var(--text-secondary); text-transform: uppercase;
    letter-spacing: 1.2px; margin-bottom: 6px;
  }}
  .card .card-val {{ font-size: 26px; font-weight: bold; line-height: 1; }}
  .card .card-unit {{ font-size: 14px; color: var(--text-secondary); margin-left: 3px; }}
  /* big ISO class indicator at the right of the counts/m³ row — the soft
     glow takes the current status color (green / orange / red) */
  .cards .iso-card {{
    text-align: center;
    border-top: 3px solid currentColor;
    box-shadow: var(--card-shadow),
                inset 0 0 22px color-mix(in srgb, currentColor 10%, transparent);
  }}
  .cards .iso-card .card-label {{ color: var(--text-secondary); }}
  .cards .iso-card .iso-card-val {{
    font-size: 28px; font-weight: bold; letter-spacing: 2px; line-height: 1;
    text-shadow: 0 0 14px color-mix(in srgb, currentColor 55%, transparent);
  }}
  .iso-channel-grid {{
    flex: 0 1 378px; min-width: 342px;
    display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));
    grid-template-rows: repeat(2, minmax(0, 1fr)); gap: 6px;
  }}
  .iso-channel-card {{
    min-width: 0; padding: 5px 5px; border: 1px solid var(--border-color);
    border-top: 3px solid currentColor; border-radius: 7px;
    background: var(--bg-card); box-shadow: var(--card-shadow);
    display: flex; flex-direction: row; align-items: center;
    justify-content: space-between; gap: 4px; line-height: 1.1;
  }}
  .iso-channel-label {{
    color: var(--text-secondary); font-size: 14px; letter-spacing: 0.2px;
    text-transform: uppercase; white-space: nowrap;
  }}
  .iso-channel-value {{ font-size: 16px; font-weight: bold; white-space: nowrap; }}
  .chart-panel {{
    border-radius: 8px; padding: 14px 14px 6px; margin-bottom: 12px;
  }}
  .chart-title {{
    font-size: 14px; color: var(--text-secondary); text-transform: uppercase;
    letter-spacing: 1.5px; margin-bottom: 6px;
  }}
  .row2 {{ display: flex; gap: 12px; margin-bottom: 12px; }}
  .row2 .chart-panel {{ flex: 0 0 calc(50% - 6px); margin-bottom: 0; }}
  .stats-strip {{
    display: flex; gap: 0; flex-wrap: wrap;
    background: var(--bg-card-alt);
    border-radius: 7px; padding: 8px 18px;
    margin-bottom: 12px; font-size: 11px;
  }}
  .stat-item {{ flex: 1.0; min-width: 110px; padding: 6px 12px 6px 0; }}
  .stat-narrow {{flex: 0.7; min-width: 80px;}}
  .stat-wide {{flex: 1.8; min-width: 80px;}}
  .stat-k {{ color: var(--text-secondary); text-transform: uppercase; letter-spacing: 0.9px; display: block; font-size:14px; white-space: nowrap; }}
  .stat-v {{ color: var(--text-accent); font-weight: bold; font-size: 22px; }}
  .stat-v.ok {{ color: var(--status-ok); }}
  .stat-v.warn {{ color: var(--status-warn); }}
  .stat-v.alert {{ color: var(--status-fault); }}
  .notif-wrap {{ position: relative; align-self: center; margin-bottom: 0; }}
  .notif-wrap {{ display: flex; align-items: center; gap: 6px; }}
  .sound-toggle {{
    height: 32px; padding: 5px 9px; border: 1px solid var(--border-color);
    border-radius: 7px; background: var(--bg-card); color: var(--text-secondary);
    font: 600 12px Arial, "Helvetica Neue", Helvetica, sans-serif;
    cursor: pointer; white-space: nowrap;
  }}
  .sound-toggle:hover {{ border-color: var(--accent-iu-light); color: var(--text-accent); }}
  .sound-toggle.enabled {{ color: var(--status-ok); border-color: currentColor; }}
  .notif-btn {{
    background: var(--bg-card);
    border: 2px solid var(--border-color);
    border-radius: 8px;
    color: var(--text-secondary);
    font-family: inherit;
    font-size: 18px;
    font-weight: 700;
    letter-spacing: 1.6px;
    text-transform: uppercase;
    padding: 5px 14px;
    cursor: pointer;
    white-space: nowrap;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    line-height: 1;
    height: 32px;
    transition: background-color 0.2s ease, border-color 0.2s ease, color 0.2s ease;
  }}

  .notif-btn:hover {{ border-color: var(--accent-iu-light); color: var(--text-accent); }}

  .notif-btn .status-dot {{
    width: 17px;
    height: 17px;

    border-radius: 50%;
    display: inline-block;

    margin-left: 6px;

    position: relative;
    top: -2px;          /* fine tuning */

    flex-shrink: 0;
  }}

  .notif-btn .status-fault {{ background: var(--status-fault); }}
  .notif-btn .status-warn  {{ background: var(--status-warn); }}
  .notif-btn .status-ok    {{ background: var(--status-ok); }}



  .notif-drop {{
    display: none; position: absolute; right: 0; top: calc(100% + 6px);
    min-width: 340px; max-width: 440px;
    max-height: 340px; overflow-y: auto;
    background: var(--bg-card); border: 1px solid var(--border-color); border-radius: 6px;
    box-shadow: var(--card-shadow);
    padding: 10px 16px 14px; z-index: 100;
    flex-direction: column; gap: 5px;
  }}
  .notif-drop.open {{ display: flex; }}
  .notif-hdr {{
    color: var(--text-secondary); font-size: 14px; font-weight: 600; text-transform: uppercase;
    letter-spacing: 2px; padding-bottom: 8px;
    border-bottom: 1px solid var(--border-color); margin-bottom: 6px;
  }}
  .notif-row {{ font-size: 15px; line-height: 1.7; }}
  .ni-ok    {{ color: var(--status-ok); }}
  .ni-warn  {{ color: var(--status-warn); }}
  .ni-alert {{ color: var(--status-fault); }}
  .ni-email {{ color: var(--status-info); }}
  .ni-info  {{ color: var(--text-primary); }}
  .ni-mute  {{ color: var(--text-secondary); }}
  /* ── TV fit mode (public dashboard only, body.fit) ────────────────────────
     The whole display fits one viewport — no scrolling on the lab monitor.
     Fixed rows (header / cards / strip) keep their natural height; the chart
     panels flex to fill whatever vertical space remains (main chart gets
     ~1.7x the height of the bottom row). Mobile and the local full-history
     dashboard keep the normal scrolling layout. */
  @media (min-width: 1100px) and (min-height: 700px) {{
    body.fit {{
      height: 100vh; overflow: hidden;
      display: flex; flex-direction: column;
      padding-bottom: 16px;
    }}
    body.fit .header, body.fit .cards, body.fit .stats-strip {{ flex: 0 0 auto; }}
    body.fit .chart-panel {{
      display: flex; flex-direction: column; min-height: 0;
    }}
    body.fit .chart-panel > div[id^="chart-"] {{
      flex: 1 1 0; min-height: 0; height: auto !important;
    }}
    body.fit .main-panel {{ flex: 1.7 1 0; margin-bottom: 12px; }}
    body.fit .row2 {{ flex: 1 1 0; min-height: 0; margin-bottom: 0; }}
    body.fit .row2 .chart-panel {{ flex: 0 0 calc(50% - 6px); }}
  }}
  /* ── mobile ───────────────────────────────────────────────────────────── */
  @media (max-width: 640px) {{
    body {{ padding: 14px 14px 30px; }}
    .header {{ margin: -14px -14px 16px; padding: 12px 14px; }}
    .header h1 {{ font-size: 15px; }}
    .row2 {{ flex-direction: column; }}
    .row2 .chart-panel {{ flex: 0 0 auto; width: 100%; }}
    .iso-channel-grid {{ flex: 1 1 100%; min-width: 0; grid-template-columns: repeat(3, minmax(0, 1fr)); }}
  }}
</style>
</head>
<body{body_cls}>

{custom_range_modal_html}

<div class="header">
  <div class="header-left">
    <img src="iu_logo.png" class="iu-logo">

    <div class="header-text">
      <h1>IU CRP ASSEMBLY SITE {'SLOW CONTROL' if local else 'DASHBOARD'}{local_badge_html}</h1>
      <div class="sub">Particulate &amp; Environmental Monitor<span class="sub-sep">&middot;</span>{instrument_name}<span class="sub-sep">&middot;</span>IU CRP Factory</div>
    </div>
  </div>

  <div class="controls">
    <div class="ctrl-group">
      <label>Time Range</label>
      <select id="sel-range" onchange="filterAndRender()">{range_options_html}</select>
    </div>
    <div class="updated">{updated_label}: {updated}</div>
    {notif_panel_html}
    <button id="theme-toggle" class="theme-toggle" type="button" aria-label="Toggle color theme">
      <span class="tt-light">&#9728;&nbsp; Light</span><span class="tt-dark">&#9790;&nbsp; Dark</span>
    </button>
  </div>
</div>

{conn_banner}

<div class="cards">{count_cards_html}{iso_class_card_html}{iso_channel_cards_html}{env_cards_html}</div>

<div class="stats-strip">
  {flag_stats_html}
  <div class="stat-item"><span class="stat-k">Samples in window</span><span class="stat-v" id="stat-n">--</span></div>
  <div class="stat-item"><span class="stat-k">{ch1_lbl} <span class="u">&micro;m</span> &mdash; mean</span><span class="stat-v" id="stat-mean1">--</span></div>
  <div class="stat-item"><span class="stat-k">{ch1_lbl} <span class="u">&micro;m</span> &mdash; peak</span><span class="stat-v" id="stat-peak1">--</span></div>
  <div class="stat-item stat-wide"><span class="stat-k">ISO 8 exceedances &nbsp;(0.5 <span class="u">&micro;m</span> &gt; 3.52M <span class="u">/m&sup3;</span>)</span><span class="stat-v" id="stat-exc7">--</span></div>
  <div class="stat-item"><span class="stat-k">Offline gaps detected</span><span class="stat-v" id="stat-gaps">--</span></div>
</div>

<div class="chart-panel main-panel">
  <div class="chart-title">Particle Concentration Over Time &nbsp;&#8212; all 6 size channels (log scale, <span class="u">counts / m&#179;</span>, ISO 14644-1 reference lines shown for 0.5 <span class="u">&micro;m</span>)</div>
  <div id="chart-counts" style="height:360px"></div>
</div>

{pm_panel_html}

<div class="row2">
  <div class="chart-panel">
    <div class="chart-title">Temperature &amp; Humidity Over Time</div>
    <div id="chart-env" style="height:280px"></div>
  </div>
</div>

<script>
const TS       = {ts_js};
const COUNTS   = {counts_traces_js};
const ISO_05_VALUES = {json.dumps(iso_05_values)};
const PM       = {pm_traces_js};
const CH1_C    = {ch1_counts_js};
const CH2_PM   = {ch2_pm_js};
const LIVE_TS  = {live_ts_js};
const TEMP_F   = {temp_f_js};
const RH_VALS  = {rh_js};
const ISO_LINES = {iso_lines_js};
const IS_LOCAL  = {is_local_js};
const IS_LIGHTHOUSE = {json.dumps(LIGHTHOUSE)};
let ACTIVE_ALERT_KEYS = {json.dumps(_active_alert_keys)};
</script>
<script>
/* chart_interactions.js — embedded by particle_plus.py::generate_dashboard_html() */
{_chart_js}
/**/
</script>
</body>
</html>"""

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    temporary = f'{output_path}.{os.getpid()}.tmp'
    with open(temporary, 'w') as f:
        f.write(html)
    os.replace(temporary, output_path)
    log(f"Dashboard HTML written → {output_path}")
    return True


def push_to_github(repo_dir, csv_path):
    """
    Copy CSV + generated HTML into the repo, commit, and push.
    Requires the repo to already be cloned and have push access
    via SSH key or token.

    If GITHUB_ENABLED is False, only generates HTML locally without git push.
    This is the safe default for new installations.
    """
    import shutil

    # Check if GitHub push is enabled
    if not GITHUB_ENABLED:
        log("GitHub push disabled (monitoring only mode)")
        log("  → Dashboard HTML generated locally, no git push")
        log("  → To enable: set github.enabled=true in config.local.yaml")
        # Still generate HTML locally (useful for debugging)
        html_path = os.path.join(repo_dir, 'index.html')
        generate_dashboard_html(csv_path, html_path)
        return True

    html_path = os.path.join(repo_dir, 'index.html')
    csv_dest  = os.path.join(repo_dir, 'data', 'live.csv')

    os.makedirs(os.path.join(repo_dir, 'data'), exist_ok=True)

    # generate fresh dashboard
    generate_dashboard_html(csv_path, html_path)

    # copy latest CSV into repo (skip if same file or not yet created)
    if os.path.exists(csv_path) and not os.path.samefile(csv_path, csv_dest):
        shutil.copy2(csv_path, csv_dest)
        log(f"Copied CSV → {csv_dest}")
    elif not os.path.exists(csv_path):
        log(f"CSV not yet created, skipping copy")
    if LIGHTHOUSE:
        shutil.copy2(ENV_SNAPSHOT_CSV, os.path.join(repo_dir, 'data', 'env_live.csv'))

    # git add + commit + push
    # Only stage known data-output files — never source code or untracked files.
    # Build list dynamically so a missing file (e.g. live.csv before first sync)
    # doesn't cause git add to fail.
    _data_files = [
        'data/live.csv',
        'data/env_live.csv',
        'index.html',
    ]
    if not LIGHTHOUSE:
        _data_files.append('data/session_baseline.txt')
    _to_stage = [f for f in _data_files
                 if os.path.exists(os.path.join(repo_dir, f))]
    if not _to_stage:
        log("No data output files to stage — skipping push")
        return True

    cmds = [
        ['git', '-C', repo_dir, 'add'] + _to_stage,
        ['git', '-C', repo_dir, 'commit', '-m',
         f'Auto-update {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}', '--'] + _to_stage,
        ['git', '-C', repo_dir, 'push', GITHUB_REMOTE, GITHUB_BRANCH],
    ]

    for cmd in cmds:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            # commit returns 1 if nothing to commit — that's ok
            if 'nothing to commit' in result.stdout:
                log("Nothing new to commit to GitHub")
                continue
            log(f"Git error: {result.stderr}", 'ERROR')
            return False
        log(f"Git: {' '.join(cmd[2:])} → OK")

    log("Dashboard pushed to GitHub Pages")
    return True


# ─── MODE FUNCTIONS ───────────────────────────────────────────────────────────

def connect():
    from pymodbus.client import ModbusTcpClient

    client = ModbusTcpClient(COUNTER_IP, port=PORT, timeout=5)
    if not client.connect():
        log("Connection failed", 'ERROR')
        return None
    log(f"Connected to {COUNTER_IP}:{PORT}")
    return client


def _background_worker():
    """
    Background thread that processes heavy tasks (CSV rebuild, GitHub push)
    during the 60s counting phase, so they don't block between samples.
    """
    while True:
        try:
            task = _background_queue.get()
            if task is None:  # Shutdown signal
                break

            task_type = task.get('type')
            if task_type == 'rebuild_and_push':
                # Heavy operations moved here from main loop
                try:
                    from features.data_manager import rebuild_live_csv
                    n_live = rebuild_live_csv(ARCHIVE_CSV, LIVE_CSV)
                    log(f"[BG] live.csv rebuilt: {n_live} records (last 30 days)")

                    # Check if it's time for GitHub push
                    should_push = task.get('should_push', False)
                    if should_push:
                        mode_dashboard()
                        log(f"[BG] GitHub push completed")
                except Exception as e:
                    log(f"[BG] Error in background task: {e}", 'ERROR')

            _background_queue.task_done()
        except Exception as e:
            log(f"[BG] Background worker error: {e}", 'ERROR')


def mode_sample():
    """
    Main 24/7 sampling loop.
    - Sets sampling params on counter
    - Starts sampling
    - Waits for completion
    - Syncs records to CSV
    - Pushes dashboard to GitHub
    - Sleeps until next cycle
    """
    log("="*55)
    log("MODE: --sample  (24/7 scheduler)")
    if HOLD_TIME_S == 0:
        log(f"  Continuous sampling (HOLD_TIME_S=0, no pause between samples)")
    elif HOLD_TIME_S < 60:
        log(f"  Sampling every {HOLD_TIME_S}s")
    else:
        log(f"  Sampling every {HOLD_TIME_S}s ({HOLD_TIME_S//60} min)")
    if GITHUB_ENABLED:
        log(f"  GitHub push: ENABLED (interval: {GITHUB_PUSH_INTERVAL_S}s / {GITHUB_PUSH_INTERVAL_S//60} min)" if GITHUB_PUSH_INTERVAL_S > 0 else "  GitHub push: ENABLED (after every sample)")
    else:
        log(f"  GitHub push: DISABLED (monitoring only)")
    log(f"  Background processing: enabled (heavy tasks during counting phase)")
    log("="*55)

    # Start background worker thread
    global _counter_online, _last_seen, _background_thread
    if _background_thread is None:
        _background_thread = threading.Thread(target=_background_worker, daemon=True)
        _background_thread.start()
        log("Background worker thread started")

    params_written = False
    last_github_push = time.time()  # Track when we last pushed to GitHub

    while True:
        with _modbus_lock:
            client = connect()
            if client is None:
                _counter_online = False
                retry_msg = "immediately" if HOLD_TIME_S == 0 else f"in {HOLD_TIME_S}s"
                log(f"Connection failed — pushing last-known dashboard, retrying {retry_msg}...")
                mode_dashboard()
            else:
                try:
                    _counter_online = True

                    if not params_written:
                        set_params(client)
                        params_written = True

                    state = get_state(client)
                    log(f"State: {state}")

                    if state == 'Stopped':
                        start_sampling(client)

                    completed = wait_for_complete(client)

                    if completed:
                        # Quick sync of new records only (minimal overhead)
                        mode_sync(client=client)
                        _last_seen = datetime.now()

                        # Queue heavy operations for background thread
                        # (CSV rebuild, GitHub push) - these run during next sample's counting phase
                        current_time = time.time()
                        time_since_last_push = current_time - last_github_push
                        should_push = (GITHUB_PUSH_INTERVAL_S == 0 or
                                       time_since_last_push >= GITHUB_PUSH_INTERVAL_S)

                        if should_push:
                            last_github_push = current_time

                        # Queue background work (runs during next counting phase)
                        _background_queue.put({
                            'type': 'rebuild_and_push',
                            'should_push': should_push
                        })

                        if should_push:
                            log(f"Queued GitHub push to background (will execute during counting)")
                        else:
                            log(f"Queued CSV rebuild to background (next push in {int(GITHUB_PUSH_INTERVAL_S - time_since_last_push)}s)")

                except Exception as e:
                    log(f"Error in sample loop: {e}", 'ERROR')
                finally:
                    client.close()

        if HOLD_TIME_S > 0:
            log(f"Sleeping {HOLD_TIME_S}s until next sample...")
            time.sleep(HOLD_TIME_S)
        else:
            log(f"Continuous mode: starting next sample immediately")
            # Brief pause to prevent CPU spinning (allow other threads to run)
            time.sleep(0.1)


def mode_sync(client=None):
    """Pull all records from counter → CSV, optionally erase"""
    log("MODE: --sync")
    own_client = client is None
    if own_client:
        client = connect()
        if client is None:
            return False

    try:
        sync_counter_clock(client)   # set RTC so new records get real timestamps
        total = get_record_count(client)
        log(f"Records on counter: {total}")

        # ── determine last synced record with cross-validation ────────────────
        # Prefer counter_state.json (written after every sync + after every erase).
        # Fall back to scanning the archive CSV only on first run before state file exists.
        # CRITICAL: Cross-validate record numbers with timestamps to prevent:
        #   1. Duplicate data if state file is corrupted
        #   2. Stale data if counter was manually reset but state wasn't
        from features.data_manager import (get_last_synced, set_last_synced,
                                            rebuild_live_csv, get_archive_last_timestamp)

        # Get last synced record number from state file
        if os.path.exists(COUNTER_STATE):
            last_saved = get_last_synced(COUNTER_STATE)
        else:
            last_saved = 0
            if os.path.exists(ARCHIVE_CSV):
                with open(ARCHIVE_CSV, 'r') as f:
                    for row in csv.DictReader(f):
                        try:
                            n = int(float(row.get('record_number', 0) or 0))
                            if n > last_saved:
                                last_saved = n
                        except (ValueError, TypeError):
                            pass

        # Cross-validate: get timestamp of last archived record
        archive_last_rec, archive_last_ts = get_archive_last_timestamp(ARCHIVE_CSV)

        # Safety check: If archive says it has more records than state file claims,
        # trust the archive (state file might be corrupted/stale)
        if archive_last_rec > last_saved:
            log(f"Sync state mismatch detected: state says {last_saved}, "
                f"archive has record {archive_last_rec}. Using archive value.", 'WARN')
            last_saved = archive_last_rec

        # ── detect counter erase / reset ─────────────────────────────────────
        # If the counter has fewer records than our last synced number, the counter
        # was erased and its record numbers restarted from 1.  Reset to sync from 1.
        if last_saved > total:
            log(f"Counter reset detected: last_synced={last_saved} but counter_total={total}. "
                f"Restarting sync from record 1.", 'WARN')
            last_saved = 0

        if last_saved >= total:
            log(f"Already up to date (synced to record {last_saved}, counter has {total})")
            return True

        start = last_saved + 1
        n_new = total - last_saved
        log(f"New records to sync: {n_new}  (records {start}–{total})")

        if n_new < MIN_RECORDS_TO_SYNC:
            log("Below sync threshold, skipping")
            return True

        records = []
        failed  = []

        for i in range(start, total + 1):
            try:
                latch_record(client, i)
                data = read_latched_record(client)
                if data:
                    data['sync_time'] = datetime.now().isoformat()
                    records.append(data)
                    _ts_ok = data.get('timestamp_valid', None)
                    log(f"  [{i:4d}/{total}] (new {i-last_saved}/{n_new}) "
                        f"Date: {data.get('date','') or '(empty)'}  "
                        f"Time: {data.get('time','') or '(empty)'}  "
                        f"ts_valid={_ts_ok}  "
                        f"temp={data.get('temp_C','?')}C  "
                        f"RH={data.get('RH_pct','?')}%  "
                        f"ch1={data.get('ch1_diff_m3','?')}/m³")
                else:
                    failed.append(i)
            except Exception as e:
                log(f"  [{i:4d}/{total}] Error: {e}", 'ERROR')
                failed.append(i)

        # ── validate timestamps before saving ────────────────────────────────
        # Detect if new data is older than archive (stale counter data)
        if archive_last_ts and records:
            # Parse timestamp from first new record
            first_new = records[0]
            new_ts = None
            d = first_new.get('date', '').strip()
            t = first_new.get('time', '').strip()
            if d and t:
                try:
                    from datetime import datetime as dt_parse
                    new_ts = dt_parse.strptime(f"{d} {t}", '%Y-%m-%d %H:%M:%S')
                except ValueError:
                    pass

            # If we can parse timestamps, verify new data is newer than archive
            if new_ts and new_ts < archive_last_ts:
                log(f"CRITICAL: New data timestamp ({d} {t}) is OLDER than archive "
                    f"last timestamp ({archive_last_ts.strftime('%Y-%m-%d %H:%M:%S')})", 'ERROR')
                log(f"This suggests counter has stale data or was manually reset.", 'ERROR')
                log(f"Refusing to save {len(records)} stale records to prevent data corruption.", 'ERROR')
                log(f"Recommended action: Erase counter manually with force_erase.py", 'ERROR')
                return False

        # ── save to archive (never trimmed) ──────────────────────────────────
        saved = save_to_csv(records, ARCHIVE_CSV)

        if failed:
            log(f"WARNING: {len(failed)} failed — NOT erasing", 'WARN')
            return False

        # ── update sync state ─────────────────────────────────────────────────
        # (live.csv rebuild moved to background thread to minimize overhead)
        if saved:
            set_last_synced(COUNTER_STATE, total)

        # ── auto-erase counter above TRIM_CAP ─────────────────────────────────
        # Erase only after features/auto_erase.py independently verifies that
        # every counter record is present in the permanent archive.
        if saved:
            from features.auto_erase import verified_auto_erase
            verified_auto_erase(client, total,
                                archive_csv=ARCHIVE_CSV,
                                state_path=COUNTER_STATE,
                                cap=TRIM_CAP, erase_fn=erase_counter,
                                log=log, force=ERASE_AFTER_SYNC)

        return True

    finally:
        if own_client:
            client.close()


def mode_live():
    """
    Continuously snapshot live (in-progress) data to ENV_SNAPSHOT_CSV.
    Useful for watching what the counter is currently seeing (temp/RH).
    Trims the snapshot file to the last 30 days every 6 hours.
    """
    log("MODE: --live  (streaming live snapshots every 10s)")
    log(f"  Output: {ENV_SNAPSHOT_CSV}")
    log("  Ctrl+C to stop")

    from features.data_manager import trim_env_csv
    _last_trim = time.time()

    while True:
        # skip this cycle if the sample thread is using the counter
        if not _modbus_lock.acquire(blocking=False):
            time.sleep(10)
            continue
        try:
            client = connect()
            if client is None:
                time.sleep(30)
                continue
            try:
                data = read_live_snapshot(client)
                if data:
                    save_to_csv([data], ENV_SNAPSHOT_CSV)
                    log(f"Live: "
                        f"Date: {data.get('date','') or '(empty)'}  "
                        f"Time: {data.get('time','') or '(empty)'}  "
                        f"ts_valid={data.get('timestamp_valid',None)}  "
                        f"temp={data.get('temp_C')}C  "
                        f"RH={data.get('RH_pct')}%  "
                        f"ch1={data.get('ch1_diff_m3')}/m³")
            except Exception as e:
                log(f"Live error: {e}", 'ERROR')
            finally:
                client.close()
        finally:
            _modbus_lock.release()

        # trim env snapshots to 30 days every 6 hours
        if time.time() - _last_trim > 21600:
            n_kept = trim_env_csv(ENV_SNAPSHOT_CSV)
            log(f"Trimmed env_live.csv to 30 days: {n_kept} rows kept")
            _last_trim = time.time()

        time.sleep(10)


def mode_trim():
    """Flush new records to archive then erase counter if above TRIM_CAP.

    Delegates entirely to mode_sync(), which already handles:
      • counter_state.json-based last-synced tracking
      • post-erase counter-reset detection
      • auto-erase when total > TRIM_CAP
    trim_counter.py is kept as a standalone emergency tool only.
    """
    log(f"MODE: --trim  (cap={TRIM_CAP})")
    return mode_sync()


def mode_dashboard():
    """Generate HTML and push to GitHub Pages (if enabled)"""
    if not GITHUB_ENABLED:
        log("MODE: --dashboard (GitHub push disabled)")
        log("  Generating dashboard HTML locally only")
        log("  To enable GitHub push: set github.enabled=true in config.local.yaml")
        generate_dashboard_html(LIVE_CSV, os.path.join(GITHUB_REPO_DIR, 'index.html'))
        return

    if LIGHTHOUSE and not all(os.path.exists(path) for path in (LIVE_CSV, ENV_SNAPSHOT_CSV)):
        log('Run Lighthouse sync before publishing', 'WARN')
        return False
    log("MODE: --dashboard (GitHub push enabled)")
    return push_to_github(GITHUB_REPO_DIR, LIVE_CSV)


def mode_all():
    """
    Run sampling + live streaming + dashboard updates together.
    Recommended for the tmux session on noether.
    """
    import threading
    from features.data_manager import (migrate_old_files, migrate_archive_dir,
                                       rebuild_live_csv, trim_env_csv)

    log("MODE: --all  (sample + live + dashboard)")
    if GITHUB_ENABLED:
        log(f"  GitHub push: ENABLED → {GITHUB_REPO_DIR}")
    else:
        log(f"  GitHub push: DISABLED (monitoring only)")
        log(f"  To enable: set github.enabled=true in config.local.yaml")

    # ── one-time migration from legacy file names ─────────────────────────────
    migrate_old_files(DATA_DIR)
    # one-time copy of the archive + sync state into the project space
    migrate_archive_dir(DATA_DIR, ARCHIVE_DIR)
    log(f"Data file migration check complete (archive dir: {ARCHIVE_DIR})")

    # ── rebuild live.csv from archive at startup ──────────────────────────────
    if os.path.exists(ARCHIVE_CSV):
        n_live = rebuild_live_csv(ARCHIVE_CSV, LIVE_CSV)
        log(f"Startup: live.csv rebuilt with {n_live} records (last 30 days)")
    trim_env_csv(ENV_SNAPSHOT_CSV)

    # write PID so --stop can find and signal this process
    with open(PID_FILE, 'w') as _pf:
        _pf.write(str(os.getpid()))

    # record how many records the counter already had before this session —
    # those are pre-existing data of unknown age and will be excluded from charts
    try:
        _cl = connect()
        if _cl:
            _baseline = get_record_count(_cl)
            _cl.close()
            with open(SESSION_FILE, 'w') as _sf:
                _sf.write(str(_baseline))
            log(f"Session baseline: {_baseline} pre-existing counter records (excluded from charts)")
    except Exception as _e:
        log(f"Could not read session baseline: {_e}", 'WARN')

    try:
        t_live = threading.Thread(target=mode_live, daemon=True)
        t_live.start()

        # main thread runs the scheduler (includes dashboard push after each sync)
        mode_sample()
    finally:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)


def mode_lighthouse(once=False):
    import fcntl
    from features.data_manager import rebuild_live_csv
    from features.lighthouse_5016 import (
        load_saved_keys, open_counter, read_new_records, rebuild_environment,
    )

    global _counter_online, _last_seen
    port = _cfg('counter', 'serial_port', None)
    address = int(_cfg('counter', 'unit_address', 1))
    temperature_unit = str(_cfg('counter', 'temperature_unit', 'F')).upper()
    timestamp_is_local = _cfg('counter', 'timestamp_is_local', False)
    if not port or not 1 <= address <= 63 or temperature_unit not in ('F', 'C') or LIGHTHOUSE_POLL_S <= 0:
        raise SystemExit('Configure serial_port, unit_address (1–63), temperature_unit (F/C), and poll_interval_s (>0)')

    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(LIVE_CSV), exist_ok=True)
    with open(f'{ARCHIVE_DIR}/collector.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('The Lighthouse collector is already running')
        saved = load_saved_keys(ARCHIVE_CSV)
        pending_publish = os.path.exists(LIVE_CSV)
        last_publish = float('-inf')
        rebuild = True
        if not once:
            with open(PID_FILE, 'w') as pid_file:
                pid_file.write(str(os.getpid()))
        try:
            while True:
                previous_online = _counter_online
                records = []
                try:
                    with open_counter(port, address) as instrument:
                        records = read_new_records(instrument, set(saved), temperature_unit, timestamp_is_local)
                    _counter_online = True
                    _last_seen = datetime.now()
                except OSError as error:
                    if previous_online or once:
                        log(f'Lighthouse 5016 connection/read failed: {error}', 'ERROR')
                    _counter_online = False

                if records:
                    save_to_csv(records, ARCHIVE_CSV)
                    saved.extend(row['sample_key'] for row in records)
                    rebuild = True
                if rebuild and saved:
                    rebuild_live_csv(ARCHIVE_CSV, LIVE_CSV, exclude_columns=('status_word', 'sample_key'))
                    rebuild_environment(LIVE_CSV, ENV_SNAPSHOT_CSV)
                    pending_publish = True
                if once:
                    if _counter_online and not records:
                        log('No new completed Lighthouse samples')
                    return _counter_online
                if rebuild or _counter_online != previous_online:
                    generate_dashboard_html(LIVE_CSV, os.path.join(BASE_DIR, 'index.html'))
                    pending_publish = True
                if (GITHUB_ENABLED and pending_publish and os.path.exists(LIVE_CSV)
                        and time.monotonic() - last_publish >= GITHUB_PUSH_INTERVAL_S):
                    last_publish = time.monotonic()
                    pending_publish = not mode_dashboard()
                rebuild = False
                time.sleep(LIGHTHOUSE_POLL_S)
        finally:
            if not once:
                os.unlink(PID_FILE)


# ─── ENTRY POINT ──────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description='IU CRP particle counter logger and dashboard')
    parser.add_argument('--sample',    action='store_true',
                        help='Run 24/7 sampling scheduler')
    parser.add_argument('--sync',      action='store_true',
                        help='One-shot: pull all records to CSV')
    parser.add_argument('--live',      action='store_true',
                        help='Stream live current data to CSV')
    parser.add_argument('--dashboard', action='store_true',
                        help='Generate HTML and push to GitHub Pages')
    parser.add_argument('--all',       action='store_true',
                        help='Run everything (recommended for tmux)')
    parser.add_argument('--stop',      action='store_true',
                        help='Gracefully stop a running --all instance')
    parser.add_argument('--trim',      action='store_true',
                        help=f'Flush + erase counter if records > TRIM_CAP ({TRIM_CAP})')
    args = parser.parse_args()

    os.makedirs(BASE_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)

    if args.stop:
        if os.path.exists(PID_FILE):
            with open(PID_FILE) as _pf:
                _pid = int(_pf.read().strip())
            os.kill(_pid, signal.SIGTERM)
            print(f"Stop signal sent to particle monitor (PID {_pid}).")
            print("The current sample cycle will finish, then the process will exit.")
        else:
            print("No running particle monitor found (no PID file).")
        return
    elif COUNTER_MODEL not in ('particles_plus_7301', 'lighthouse_5016'):
        parser.error(f'Unknown counter.model: {COUNTER_MODEL}')
    elif LIGHTHOUSE and args.trim:
        parser.error('--trim is for the Particles Plus counter. The 5016 buffer wraps automatically.')
    elif LIGHTHOUSE and args.sync:
        if not mode_lighthouse(once=True):
            raise SystemExit(1)
    elif LIGHTHOUSE and (args.all or args.sample or args.live):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        mode_lighthouse()
    elif args.sample:
        mode_sample()
    elif args.sync:
        mode_sync()
    elif args.live:
        mode_live()
    elif args.dashboard:
        if mode_dashboard() is False:
            raise SystemExit(1)
    elif args.all:
        mode_all()
    elif args.trim:
        mode_trim()
    else:
        parser.print_help()


if __name__ == '__main__':
    main()
