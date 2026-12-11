"""Small file-mailbox primitives; no model, desktop connection or scheduler."""
import ctypes
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


def instant(value):
    try:
        d = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError, TypeError):
        return None


def elapsed_ms(start, end):
    a, b = instant(start), instant(end)
    if a is None or b is None or b < a:
        return None
    return round((b - a).total_seconds() * 1000, 3)


def native_time(value):
    try:
        if isinstance(value, (float, int)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value / 1000 if value > 100_000_000_000 else value,
                                          timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        pass
    return None


def write(path, data, exclusive=False):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        if exclusive:
            os.link(temp, path)
        else:
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def observations(previous, record, at=None):
    """Preserve first observations. Never invent timestamps for old verified tasks."""
    at = at or now()
    for flag, field in [('delivery_verified', 'first_delivery_observed_at'),
                        ('reply_verified', 'first_reply_observed_at')]:
        if previous.get(field):
            record[field] = previous[field]
        elif record.get(flag) and not previous.get(flag):
            record[field] = at
    for start, end, field in [
        ('created_at', 'first_delivery_observed_at', 'delivery_observed_ms'),
        ('created_at', 'first_reply_observed_at', 'reply_observed_ms'),
        ('created_at', 'native_delivery_at', 'native_delivery_ms'),
        ('created_at', 'native_reply_at', 'native_reply_ms')]:
        value = elapsed_ms(record.get(start), record.get(end))
        if value is not None:
            record[field] = value


class DirectorySignal:
    """Windows directory-change wait, with a bounded reconciliation timeout."""
    def __init__(self, path):
        self.handle = None; self.mode = 'timed_reconciliation'
        Path(path).mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            from ctypes import wintypes as w
            self.api = ctypes.WinDLL('kernel32', use_last_error=True)
            self.api.FindFirstChangeNotificationW.argtypes = [w.LPCWSTR, w.BOOL, w.DWORD]
            self.api.FindFirstChangeNotificationW.restype = w.HANDLE
            self.api.FindNextChangeNotification.argtypes = [w.HANDLE]
            self.api.FindNextChangeNotification.restype = w.BOOL
            self.api.FindCloseChangeNotification.argtypes = [w.HANDLE]
            self.api.FindCloseChangeNotification.restype = w.BOOL
            self.api.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
            self.api.WaitForSingleObject.restype = w.DWORD
            h = self.api.FindFirstChangeNotificationW(str(Path(path).resolve()), False, 0x19)
            if h not in (None, ctypes.c_void_p(-1).value):
                self.handle = h; self.mode = 'windows_directory_notification'

    def wait(self, seconds=5):
        if self.handle is None:
            time.sleep(seconds); return False
        result = self.api.WaitForSingleObject(self.handle, max(1, int(seconds * 1000)))
        if result == 0:
            if not self.api.FindNextChangeNotification(self.handle):
                self.close(); self.mode = 'timed_reconciliation'
            return True
        if result != 258:  # WAIT_TIMEOUT; re-arm only after a signalled wait.
            self.close(); self.mode = 'timed_reconciliation'
        return False

    def close(self):
        if self.handle is not None:
            self.api.FindCloseChangeNotification(self.handle); self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
