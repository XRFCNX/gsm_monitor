# GSM Monitor

Live & file-based GSM decoder with optional Qt GUI.

## System dependencies (Ubuntu 24.04)

    sudo apt install python3-gnuradio gr-gsm gr-osmosdr \
                     python3-pyqt5 python3-gr-qtgui rtl-sdr

## Run

    ./run.py --live --fc 935.6M --gui
    ./run.py --live --arfcn 3 --sdr-args "rtl=0" --sdr-gain 30 -v
    ./run.py -c capture.cfile -f 935.6M -m BCCH -v
    ./run.py -b bursts.bin -m TCHF -t 1 -k 1234567890ABCDEF

Or, as a Python module:

    python3 -m gsm_monitor --live --fc 935.6M --gui

Or, after `pip install -e .`:

    gsm-monitor --live --fc 935.6M --gui

## GUI keyboard shortcuts

| Key | Action |
|-----|--------|
| Ctrl+P | Pause / Start |
| Ctrl+← / Ctrl+→ | −/+ 200 kHz coarse |
| Ctrl+Shift+← / Ctrl+Shift+→ | −/+ 20 kHz fine |
| Ctrl+R | Apply & Restart decoder |
| Ctrl+L | Clear log |
| Ctrl+E | Toggle cfile recording |
| Ctrl+S | Save screenshot |