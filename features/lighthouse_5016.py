"""Read completed Lighthouse Handheld 5016 records over Modbus ASCII."""

import csv
import hashlib
import math
import os
import struct
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

CHANNELS_UM = (0.5, 0.7, 1.0, 3.0, 5.0, 10.0)
BUFFER_CAPACITY = 3000
INVALID_PARTICLE_FLAGS = 0x4F  # Laser, flow, overflow, service and sampler alerts


def _u32(words):
    return (words[0] << 16) | words[1]


def _analog(words):
    # Word order verified by the original 5016 reader against the device screen.
    value = struct.unpack('>f', struct.pack('>HH', words[1], words[0]))[0]
    return value if math.isfinite(value) else None


@contextmanager
def open_counter(port, address):
    import minimalmodbus

    instrument = minimalmodbus.Instrument(port, address, mode=minimalmodbus.MODE_ASCII)
    try:
        instrument.serial.baudrate = 19200
        instrument.serial.bytesize = 8
        instrument.serial.parity = 'N'
        instrument.serial.stopbits = 1
        instrument.serial.timeout = 1
        yield instrument
    finally:
        instrument.serial.close()


def read_new_records(instrument, saved_keys, temperature_unit, timestamp_is_local=False):
    """Read backwards to an archived record, then return new records oldest first."""
    model_words = instrument.read_registers(14, 8, functioncode=3)
    model = struct.pack('>8H', *model_words).split(b'\0', 1)[0].decode('ascii').strip()
    if '5016' not in model:
        raise OSError(f'Expected Lighthouse 5016, found {model!r}')
    serial = _u32(instrument.read_registers(4, 2, functioncode=3))
    flow_raw, count = instrument.read_registers(22, 2, functioncode=3)
    if not 0 <= count <= BUFFER_CAPACITY:
        raise OSError(f'Invalid Lighthouse record count: {count}')
    flow_cfm = flow_raw / 100

    records = []
    seen = set()
    for index in range(count - 1, -1, -1):
        # The write only selects a stored sample. It does not change sampling.
        instrument.write_register(24, index, functioncode=6)
        time.sleep(0.05)
        words = instrument.read_registers(0, 16, functioncode=4)
        words += instrument.read_registers(16, 4, functioncode=4)
        analog_mask, particle_mask = instrument.read_registers(72, 2, functioncode=4)
        if instrument.read_registers(0, 2, functioncode=4) != words[:2]:
            raise OSError('Selected Lighthouse record changed while reading')
        counts = [
            _u32(words[8 + 2*i:10 + 2*i]) if particle_mask & (1 << i) else None
            for i in range(len(CHANNELS_UM))
        ]
        key_data = [serial, particle_mask, *words[:8], *[count or 0 for count in counts]]
        key = hashlib.sha256(struct.pack('>IH8H6I', *key_data)).hexdigest()
        if key in saved_keys:
            break
        if key in seen:
            continue
        seen.add(key)

        analog = instrument.read_registers(40, 4, functioncode=4) if analog_mask & 3 else ()
        if instrument.read_registers(0, 2, functioncode=4) != words[:2]:
            raise OSError('Selected Lighthouse record changed while reading')
        epoch = _u32(words)
        if timestamp_is_local:
            timestamp = datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)
        else:
            timestamp = datetime.fromtimestamp(epoch)
        duration = _u32(words[2:4])
        if not duration or timestamp.year < 2000:
            continue

        status = _u32(words[6:8])
        temp = _analog(analog[:2]) if analog_mask & 1 else None
        rh = _analog(analog[2:]) if analog_mask & 2 else None
        if temp is not None and temperature_unit == 'F':
            temp = (temp - 32) * 5 / 9
        if rh is not None and not 0 <= rh <= 100:
            rh = None
        volume_ft3 = flow_cfm * duration / 60
        valid_particle_sample = bool(volume_ft3) and not (status & INVALID_PARTICLE_FLAGS)
        volume_m3 = volume_ft3 * 0.028316846592

        row = {
            'record_number': index,
            'date': timestamp.strftime('%Y-%m-%d'),
            'time': timestamp.strftime('%H:%M:%S'),
            'location': f'Location {_u32(words[4:6])}',
            'sample_duration_s': duration,
            'flow_CFM': flow_cfm,
            'laser_ok': not bool(status & 1),
            'flow_ok': not bool(status & 2),
            'temp_ok': temp is not None,
            'rh_ok': rh is not None,
            'timestamp_valid': True,
            'temp_C': round(temp, 2) if temp is not None else None,
            'RH_pct': round(rh, 2) if rh is not None else None,
        }
        present = [count for count in counts if count is not None]
        if any(low < high for low, high in zip(present, present[1:])):
            valid_particle_sample = False
        bins = zip(CHANNELS_UM, counts, counts[1:] + [0])
        for i, (size, count, next_count) in enumerate(bins, 1):
            diff = None
            if valid_particle_sample and count is not None and next_count is not None:
                diff = count - next_count
            row.update({
                f'ch{i}_size_um': size,
                f'ch{i}_diff_counts': diff,
                f'ch{i}_diff_ft3': round(diff / volume_ft3, 3) if diff is not None else None,
                f'ch{i}_diff_m3': round(diff / volume_m3, 3) if diff is not None else None,
                f'ch{i}_diff_mass_ugm3': None,
                f'ch{i}_sum_m3': round(count / volume_m3, 3) if valid_particle_sample and count is not None else None,
                f'ch{i}_pm_ugm3': None,
            })
        row['sync_time'] = datetime.now().isoformat()
        row['status_word'] = status
        row['sample_key'] = key
        records.append(row)
    return list(reversed(records))


def load_saved_keys(path):
    """Restore deduplication from the archive itself and discard a partial tail."""
    path = Path(path)
    if not path.exists():
        return deque(maxlen=BUFFER_CAPACITY)
    with path.open('r+b') as file:
        file.seek(0, os.SEEK_END)
        end = file.tell()
        while end:
            file.seek(end - 1)
            if file.read(1) == b'\n':
                break
            end -= 1
        file.truncate(end)
    with path.open(newline='') as file:
        return deque((row['sample_key'] for row in csv.DictReader(file)), maxlen=BUFFER_CAPACITY)


def rebuild_environment(live_path, env_path):
    """Publish one environment snapshot for each completed sample."""
    temporary = f'{env_path}.tmp'
    with open(live_path, newline='') as samples, open(temporary, 'w', newline='') as output:
        writer = csv.writer(output)
        writer.writerow(['temp_C', 'RH_pct', 'snapshot_time'])
        for row in csv.DictReader(samples):
            writer.writerow([row['temp_C'], row['RH_pct'], f"{row['date']}T{row['time']}"])
    os.replace(temporary, env_path)
