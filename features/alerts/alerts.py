#!/usr/bin/env python3
"""
WLC High Bay Clean Room - Environmental Alert System
=====================================================
Reads the latest measurements from the live CSV written by particle_plus.py
and sends an email alert when any monitored parameter crosses a threshold.

Run this script on a cron schedule (e.g., every 10 minutes):
    */10 * * * * python3 /home/rraut/particle_plus/features/alerts/alerts.py

Alert conditions (all configurable below):
    - Relative humidity < RH_LOW_PCT   (default < 20%, dry air / static risk)
    - Relative humidity > RH_HIGH_PCT  (default > 90%, condensation / moisture risk)
    - Temperature < TEMP_LOW_F         (default < 33 degF, abnormal cold)
    - Temperature > TEMP_HIGH_F        (default > 120 degF, thermal excursion)
    - Particle count (0.3 µm) > PARTICLE_HIGH_M3 (contamination event)
    - Counter offline for > OFFLINE_ALERT_MIN minutes

Email is sent via SMTP (Gmail app password by default). A state file
prevents repeat alerts; each condition must recover before re-triggering.
"""

import csv
import json
import os
import smtplib
import ssl
import sys
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import particle_plus as monitor

# ─── CONFIGURATION ────────────────────────────────────────────────────────────

# Paths (must match particle_plus.py config)
BASE_DIR    = '/home/rraut/particle_plus'
LIVE_CSV    = f'{BASE_DIR}/data/live.csv'
MEAS_CSV    = f'{BASE_DIR}/data/measurements.csv'
STATE_FILE  = f'{BASE_DIR}/data/alert_state.json'
LOG_FILE    = f'{BASE_DIR}/alert_log.txt'
DASHBOARD_URL = 'https://rohit-raut.github.io/WLC-High-Bay-Monitoring/'
LOCATION = 'WLC High Bay (Wright Lab, Yale University)'
INSTRUMENT = 'Particles Plus Model 7301'
if monitor.LIGHTHOUSE:
    BASE_DIR = monitor.BASE_DIR
    LIVE_CSV = MEAS_CSV = monitor.LIVE_CSV
    STATE_FILE = os.path.join(os.path.dirname(LIVE_CSV), 'alert_state.json')
    LOG_FILE = f'{BASE_DIR}/alert_log.txt'
    DASHBOARD_URL = 'https://szhang17phys.github.io/IU-CRP-Monitoring/'
    LOCATION = 'IU CRP Factory'
    INSTRUMENT = 'Lighthouse Handheld 5016'

# Alert thresholds
RH_LOW_PCT          = 20.0    # % - dry air / electrostatic risk
RH_HIGH_PCT         = 90.0    # % - condensation / moisture risk
TEMP_LOW_F          = 33.0    # degF - abnormally cold / potential freeze risk
TEMP_HIGH_F         = 120.0   # degF - thermal excursion
# Tent target is ISO 8. ISO 14644-1 defines no 0.3 µm limit for classes 7-9,
# so this uses the class-formula equivalent 10^8 x (0.1/0.3)^2.08 ~= 10.2M /m³
# (CUMULATIVE >= 0.3 µm counts).
PARTICLE_HIGH_M3    = 10_200_000  # counts/m³ cumulative at 0.3 µm - worse than ISO 8 equiv.
PARTICLE_SIZE_UM = 0.3
if monitor.LIGHTHOUSE:
    PARTICLE_SIZE_UM = 0.5
    PARTICLE_HIGH_M3 = 3_520_000
OFFLINE_ALERT_MIN   = 90      # minutes without a new record before alerting

# Email settings
SMTP_HOST = 'smtp.gmail.com'
SMTP_PORT = 465   # SSL port

# Credentials are loaded from alerts_secrets.py (gitignored, lives only on noether).
# Copy alerts_secrets.example.py -> alerts_secrets.py and fill in your values.
# If alerts_secrets.py is missing, falls back to environment variables:
#   EMAIL_SENDER, EMAIL_PASSWORD, EMAIL_RECIPIENTS (comma-separated).
try:
    import sys as _sys, os as _os
    _sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
    from alerts_secrets import EMAIL_SENDER, EMAIL_PASSWORD, EMAIL_RECIPIENTS
except ImportError:
    import os as _os
    EMAIL_SENDER     = _os.environ.get('EMAIL_SENDER', '')
    EMAIL_PASSWORD   = _os.environ.get('EMAIL_PASSWORD', '')
    _rcpt            = _os.environ.get('EMAIL_RECIPIENTS', '')
    EMAIL_RECIPIENTS = [r.strip() for r in _rcpt.split(',') if r.strip()]
    if not EMAIL_SENDER or not EMAIL_PASSWORD or not EMAIL_RECIPIENTS:
        print("ERROR: Email credentials not configured.")
        print("  Copy features/alerts/alerts_secrets.example.py to")
        print("  features/alerts/alerts_secrets.py and fill in your Gmail details.")
        raise SystemExit(1)

ALERT_SUBJECT_PREFIX = '[IU CRP]' if monitor.LIGHTHOUSE else '[WLC Clean Room]'

# Cooldown: once an alert fires, do not re-fire the SAME condition for this long
COOLDOWN_HOURS = 2

# ──────────────────────────────────────────────────────────────────────────────


def log(msg):
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    with open(LOG_FILE, 'a') as f:
        f.write(line + '\n')


def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(state):
    with open(STATE_FILE, 'w') as f:
        json.dump(state, f, indent=2)


def cooldown_expired(state, key):
    """Return True if enough time has passed since the last alert for this key."""
    last = state.get(key)
    if last is None:
        return True
    try:
        last_dt = datetime.fromisoformat(last)
        return datetime.now() - last_dt > timedelta(hours=COOLDOWN_HOURS)
    except Exception:
        return True


def send_email(subject, body):
    """Send a plain-text alert email via SMTP SSL."""
    msg = EmailMessage()
    msg['Subject'] = f'{ALERT_SUBJECT_PREFIX} {subject}'
    msg['From']    = EMAIL_SENDER
    msg['To']      = ', '.join(EMAIL_RECIPIENTS)
    msg.set_content(body)

    context = ssl.create_default_context()
    try:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context) as server:
            server.login(EMAIL_SENDER, EMAIL_PASSWORD)
            server.send_message(msg)
        log(f"Alert email sent: {subject}")
        return True
    except Exception as e:
        log(f"ERROR sending email: {e}")
        return False


def read_latest_live():
    """Return the most recent row from live.csv as a dict, or None."""
    if not os.path.exists(LIVE_CSV):
        return None
    try:
        with open(LIVE_CSV) as f:
            rows = list(csv.DictReader(f))
        return rows[-1] if rows else None
    except Exception:
        return None


def read_latest_measurement():
    """Return the most recent completed sample from measurements.csv, or None."""
    if not os.path.exists(MEAS_CSV):
        return None
    try:
        with open(MEAS_CSV) as f:
            rows = list(csv.DictReader(f))
        return rows[-1] if rows else None
    except Exception:
        return None


def safe_float(val):
    try:
        return float(val) if val not in (None, '', 'None') else None
    except (ValueError, TypeError):
        return None


def check_alerts():
    state   = load_state()
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    fired   = False

    meas = read_latest_measurement()
    live = meas if monitor.LIGHTHOUSE else read_latest_live()

    # Use live reading for RH and temperature (10-second resolution)
    # Fall back to latest completed sample if live CSV is unavailable
    source = live if live is not None else meas
    if source is None:
        log("No data available to check.")
        return

    rh      = safe_float(source.get('RH_pct'))
    temp_c  = safe_float(source.get('temp_C'))
    temp_f  = round(temp_c * 9/5 + 32, 1) if temp_c is not None else None

    particle_m3 = None
    if meas:
        for channel in range(1, 7):
            if safe_float(meas.get(f'ch{channel}_size_um')) == PARTICLE_SIZE_UM:
                particle_m3 = safe_float(meas.get(f'ch{channel}_sum_m3'))
                break

    # Timestamp of latest measurement to check offline status
    last_meas_dt = None
    if meas:
        d = (meas.get('date') or '').strip()
        t = (meas.get('time') or '').strip()
        if d and t:
            try:
                last_meas_dt = datetime.strptime(f"{d} {t}", '%Y-%m-%d %H:%M:%S')
            except ValueError:
                pass
        if last_meas_dt is None:
            sync = (meas.get('sync_time') or '').strip()
            if sync:
                try:
                    last_meas_dt = datetime.fromisoformat(sync)
                except ValueError:
                    pass

    log(f"Check: RH={rh}%  Temp={temp_f}F  particles={particle_m3}/m³  "
        f"last_meas={last_meas_dt.strftime('%H:%M') if last_meas_dt else 'unknown'}")

    # ── RH LOW ────────────────────────────────────────────────────────────────
    if rh is not None and rh < RH_LOW_PCT:
        key = 'rh_low'
        if cooldown_expired(state, key):
            body = (
                f"ALERT: Low Relative Humidity\n\n"
                f"Current RH:   {rh:.1f}%\n"
                f"Threshold:    < {RH_LOW_PCT:.0f}%\n\n"
                f"Low humidity increases static discharge risk, which can damage\n"
                f"detector components during assembly. Verify clean room HVAC status.\n\n"
                f"Timestamp:    {now_str}\n"
                f"Location:     {LOCATION}\n"
                f"Instrument:   {INSTRUMENT}\n"
            )
            if send_email(f"LOW HUMIDITY: {rh:.1f}% (threshold {RH_LOW_PCT:.0f}%)", body):
                state[key] = datetime.now().isoformat()
                fired = True
        else:
            log(f"RH low ({rh:.1f}%) but cooldown active for 'rh_low'")
    else:
        # Clear cooldown once condition recovers
        state.pop('rh_low', None)

    # ── RH HIGH ───────────────────────────────────────────────────────────────
    if rh is not None and rh > RH_HIGH_PCT:
        key = 'rh_high'
        if cooldown_expired(state, key):
            body = (
                f"ALERT: High Relative Humidity\n\n"
                f"Current RH:   {rh:.1f}%\n"
                f"Threshold:    > {RH_HIGH_PCT:.0f}%\n\n"
                f"High humidity can cause condensation on detector surfaces and\n"
                f"increase particle adhesion. Verify clean room HVAC status.\n\n"
                f"Timestamp:    {now_str}\n"
                f"Location:     {LOCATION}\n"
                f"Instrument:   {INSTRUMENT}\n"
            )
            if send_email(f"HIGH HUMIDITY: {rh:.1f}% (threshold {RH_HIGH_PCT:.0f}%)", body):
                state[key] = datetime.now().isoformat()
                fired = True
        else:
            log(f"RH high ({rh:.1f}%) but cooldown active for 'rh_high'")
    else:
        state.pop('rh_high', None)

    # ── TEMP LOW ──────────────────────────────────────────────────────────────
    if temp_f is not None and temp_f < TEMP_LOW_F:
        key = 'temp_low'
        if cooldown_expired(state, key):
            body = (
                f"ALERT: Low Temperature\n\n"
                f"Current temp: {temp_f:.1f} degF ({temp_c:.1f} degC)\n"
                f"Threshold:    < {TEMP_LOW_F:.0f} degF\n\n"
                f"Abnormally low temperature may indicate HVAC failure or\n"
                f"unintended cold exposure in the clean room. Verify environmental\n"
                f"controls and check that heating is functioning correctly.\n\n"
                f"Timestamp:    {now_str}\n"
                f"Location:     {LOCATION}\n"
                f"Instrument:   {INSTRUMENT}\n"
            )
            if send_email(f"LOW TEMPERATURE: {temp_f:.1f}F (threshold {TEMP_LOW_F:.0f}F)", body):
                state[key] = datetime.now().isoformat()
                fired = True
        else:
            log(f"Temp low ({temp_f:.1f}F) but cooldown active for 'temp_low'")
    else:
        state.pop('temp_low', None)

    # ── TEMP HIGH ─────────────────────────────────────────────────────────────
    if temp_f is not None and temp_f > TEMP_HIGH_F:
        key = 'temp_high'
        if cooldown_expired(state, key):
            body = (
                f"ALERT: High Temperature\n\n"
                f"Current temp: {temp_f:.1f} degF ({temp_c:.1f} degC)\n"
                f"Threshold:    > {TEMP_HIGH_F:.0f} degF\n\n"
                f"Elevated temperature may indicate HVAC failure or increased\n"
                f"thermal load in the clean room. Verify environmental controls.\n\n"
                f"Timestamp:    {now_str}\n"
                f"Location:     {LOCATION}\n"
                f"Instrument:   {INSTRUMENT}\n"
            )
            if send_email(f"HIGH TEMPERATURE: {temp_f:.1f}F (threshold {TEMP_HIGH_F:.0f}F)", body):
                state[key] = datetime.now().isoformat()
                fired = True
        else:
            log(f"Temp high ({temp_f:.1f}F) but cooldown active for 'temp_high'")
    else:
        state.pop('temp_high', None)

    # ── PARTICLE COUNT HIGH ───────────────────────────────────────────────────
    if particle_m3 is not None and particle_m3 > PARTICLE_HIGH_M3:
        key = 'particle_high'
        if cooldown_expired(state, key):
            body = (
                f"ALERT: Elevated Particle Count\n\n"
                f"≥{PARTICLE_SIZE_UM} µm channel: {particle_m3:,.0f} counts/m³\n"
                f"Threshold:      > {PARTICLE_HIGH_M3:,} counts/m³\n\n"
                f"An elevated particle count at ≥{PARTICLE_SIZE_UM} µm may indicate a contamination\n"
                f"event, personnel activity, or filter degradation. Review the\n"
                f"dashboard for the full size distribution and trend.\n\n"
                f"Dashboard: {DASHBOARD_URL}\n\n"
                f"Timestamp:    {now_str}\n"
                f"Location:     {LOCATION}\n"
                f"Instrument:   {INSTRUMENT}\n"
            )
            if send_email(f"HIGH PARTICLE COUNT: {particle_m3:,.0f} /m³ at ≥{PARTICLE_SIZE_UM}µm", body):
                state[key] = datetime.now().isoformat()
                fired = True
        else:
            log(f"Particle high ({particle_m3:,.0f}/m³) but cooldown active")
    else:
        state.pop('particle_high', None)

    # ── COUNTER OFFLINE ───────────────────────────────────────────────────────
    if last_meas_dt is not None:
        offline_min = (datetime.now() - last_meas_dt).total_seconds() / 60
        if offline_min > OFFLINE_ALERT_MIN:
            key = 'counter_offline'
            if cooldown_expired(state, key):
                if monitor.LIGHTHOUSE:
                    connection_help = 'Check the collector host, 5016 power, serial cable, and sampling mode.'
                else:
                    connection_help = (
                        "Check that particle_plus.py is running on noether (tmux session 'particle') "
                        "and that the counter is powered and reachable at 10.66.66.68:502."
                    )
                body = (
                    f"ALERT: Particle Counter Appears Offline\n\n"
                    f"Last measurement: {last_meas_dt.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"Time since last record: {offline_min:.0f} minutes\n"
                    f"Threshold: > {OFFLINE_ALERT_MIN} minutes\n\n"
                    f"The particle counter has not produced a new record for an\n"
                    f"extended period. {connection_help}\n\n"
                    f"Dashboard: {DASHBOARD_URL}\n\n"
                    f"Timestamp:    {now_str}\n"
                    f"Location:     {LOCATION}\n"
                )
                if send_email(f"COUNTER OFFLINE: no data for {offline_min:.0f} min", body):
                    state[key] = datetime.now().isoformat()
                    fired = True
            else:
                log(f"Counter offline ({offline_min:.0f} min) but cooldown active")
        else:
            state.pop('counter_offline', None)

    save_state(state)
    if not fired:
        log("All parameters within normal range.")


if __name__ == '__main__':
    check_alerts()
