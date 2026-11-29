"""Pure helper functions — no GNU Radio or Qt dependencies."""
import datetime
import os
import json
import pmt

CONFIG_DIR = os.path.expanduser("~/.config/gsm_monitor")
SESSION_FILE = os.path.join(CONFIG_DIR, "last_session.json")

def timestamped_path(path, ts=None):
    if ts is None: ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    d = os.path.dirname(path) or "."
    b = os.path.basename(path)
    if "." in b:
        stem, ext = b.rsplit(".", 1)
        return os.path.join(d, "%s_%s.%s" % (stem, ts, ext))
    return os.path.join(d, "%s_%s" % (b, ts))

def save_session(data):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(SESSION_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception: pass

def load_session():
    try:
        with open(SESSION_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def format_log_message(msg):
    """Returns a dict with parsed fields for filtering."""
    ts = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
    out = {'ts': ts, 'ts_val': -1, 'ch_type': 'UNKNOWN', 'raw': '', 'text': ''}
    
    try:
        if pmt.is_pair(msg):
            meta = pmt.car(msg)
            data = pmt.cdr(msg)
            
            for key, out_key in [("timeslot", "ts_val"), ("channel_type", "ch_type")]:
                v = pmt.dict_ref(meta, pmt.intern(key), pmt.PMT_NIL)
                if not pmt.is_null(v):
                    try: out[out_key] = pmt.to_python(v)
                    except Exception: pass
            
            if pmt.is_u8vector(data):
                vec = pmt.u8vector_elements(data)
                out['raw'] = " ".join("%02x" % b for b in vec[:32])
                if len(vec) > 32: out['raw'] += " ... (%d bytes)" % len(vec)
            
            out['text'] = "%s [TS:%s] %s | %s" % (ts, out['ts_val'], out['ch_type'], out['raw'])
        else:
            out['text'] = "%s  %s" % (ts, str(msg))
    except Exception:
        out['text'] = "%s  <unparsed msg>" % ts
        
    return out