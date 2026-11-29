"""Static data: frequency bands, presets, timing constants."""
from collections import OrderedDict
import numpy as np

BAND_LOW_HZ = 900_000_000
BAND_HIGH_HZ = 1_800_000_000
BAND_STEP_HZ = 200_000
BAND_STEPS = (BAND_HIGH_HZ - BAND_LOW_HZ) // BAND_STEP_HZ
FINE_MAX_KHZ = BAND_STEP_HZ // 2 // 1000

RETUNE_DEBOUNCE_MS = 150
LOG_QUEUE_MAXLEN = 5000

CHANNEL_MODES = ['BCCH', 'BCCH_SDCCH4', 'SDCCH8', 'TCHF', 'TCHH']

BAND_PRESETS = OrderedDict([
    ("Full 900-1800 MHz",            (900_000_000, 1_800_000_000)),
    ("E-GSM downlink (925-960)",     (925_000_000,   960_000_000)),
    ("P-GSM downlink (935-960)",     (935_000_000,   960_000_000)),
    ("DCS1800 downlink (1805-1880)", (1_805_000_000, 1_880_000_000)),
    ("PCS1900 downlink (1930-1990)", (1_930_000_000, 1_990_000_000)),
    ("GSM850 downlink (869-894)",    (869_000_000,   894_000_000)),
])

SDR_HARDWARE = OrderedDict([
    ("RTL-SDR (Default)", "rtl=0"),
    ("HackRF", "hackrf=0"),
    ("Airspy", "airspy=0"),
    ("USRP (UHD)", "uhd"),
    ("SoapySDR", "soapy=0"),
])

def _build_lut(name):
    lut = np.zeros((256, 3), dtype=np.uint8)
    for i in range(256):
        t = i / 255.0
        if name == "grayscale":
            v = int(t * 255)
            lut[i] = [v, v, v]
        elif name == "inferno":
            r = int(255 * min(1.0, max(0.0, t * 3 - 0.5)))
            g = int(255 * min(1.0, max(0.0, t * 1.5 - 0.5)))
            b = int(255 * min(1.0, max(0.0, t * 2 - 1.2)))
            lut[i] = [r, g, b]
        else: # viridis / default
            if t < 0.25: u = t * 4; r,g,b = 68+u*20, u*30, 84+u*50
            elif t < 0.5: u = (t-0.25)*4; r,g,b = 88+u*20, 30+u*100, 134+u*20
            elif t < 0.75: u = (t-0.5)*4; r,g,b = 108+u*50, 130+u*100, 154-u*20
            else: u = (t-0.75)*4; r,g,b = 158+u*97, 230+u*25, 134-u*30
            lut[i] = [max(0,min(255,int(r))), max(0,min(255,int(g))), max(0,min(255,int(b)))]
    return lut

COLORMAPS = {
    "Viridis": _build_lut("viridis"),
    "Inferno": _build_lut("inferno"),
    "Grayscale": _build_lut("grayscale"),
}

TCH_CODECS = OrderedDict([
    ('FR', 5), ('EFR', 6), ('AMR12.2', 7), ('AMR10.2', 8),
    ('AMR7.95', 9), ('AMR7.4', 10), ('AMR6.7', 11), ('AMR5.9', 12),
    ('AMR5.15', 13), ('AMR4.75', 14),
])