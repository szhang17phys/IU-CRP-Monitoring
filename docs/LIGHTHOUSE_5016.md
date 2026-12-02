# Live monitoring with the Lighthouse Handheld 5016

Run the collector on a Mac or Linux host connected to the 5016 with the serial
connection used for the existing download script. The host logs completed
samples locally. GitHub Pages serves a snapshot from the publishing branch.

## Set up the counter and host

1. On the counter, set Auto mode, a 1-minute sample, a 10-second hold, and zero
   cycles for continuous operation. Turn **One Second Output** off so that the
   counter stores records. Set the clock and confirm the COMM address. Start
   sampling and leave the counter powered for monitoring.
2. Stop the previous collector before switching this checkout. Install the
   dependencies in the environment used to run the monitor and list the ports.

   ```sh
   python3 -m pip install -r requirements.txt
   python3 -m serial.tools.list_ports -v
   ```

3. Copy `config.yaml` to `config.local.yaml` if you do not have a local config.
   Add these settings to its existing `counter` and `github` sections. Substitute
   the detected serial port and the address shown on the counter.

   ```yaml
   counter:
     model: lighthouse_5016
     serial_port: /dev/ttyUSB0
     unit_address: 1
     temperature_unit: F
     timestamp_is_local: false
     poll_interval_s: 10

   github:
     enabled: false
     branch: main
     remote: origin
     push_interval_s: 300
   ```

   On Linux, a stable `/dev/serial/by-id/…` path is useful when available. On macOS,
   choose the appropriate `/dev/cu.*` port. Check the probe units against the
   counter. If an exported sample timestamp differs from the displayed local
   time by your UTC offset, check whether the instrument encodes its wall-clock
   time as epoch seconds. Set `timestamp_is_local: true` for that case.

## Verify and run

```sh
python3 particle_plus.py --sync
python3 particle_plus.py --sync
python3 particle_plus.py --all
```

The first sync imports stored 5016 samples. The second reports no new samples
if the instrument has not completed another one. Compare a fresh, flow-OK
sample's timestamp, cumulative counts and probe readings with the counter.
Local staging CSVs are under `data/lighthouse_5016/`. The permanent CSV lives in
a `lighthouse_5016` subdirectory of the configured archive location or under
the local staging directory if the archive location is unavailable.

For a dashboard preview, run `python3 local_serve.py` in another terminal and
open `http://127.0.0.1:8800/` on the collector host. The 5016 produces one new
point per completed sample (about 70 seconds with the suggested settings).
The collector checks for completed samples every 10 seconds. The dashboard
labels the last sample time, uses cumulative ≥0.5 µm for ISO exceedances, and
leaves invalid particle measurements and unavailable probe values blank.

Commit and push the code when ready. After local verification, set
`github.enabled: true` and restart `--all` to publish through the existing
GitHub Pages branch. The first available snapshot publishes immediately. New
snapshots then publish at most once per configured interval, plus GitHub Pages
deployment time. The browser reloads the dashboard every minute. Public `data/live.csv`, `data/env_live.csv` and `index.html`
are generated from the 5016. The previous 7301 archive remains available
outside the 5016 monitoring path.
