# Photo vectors for smart search (runs on your PC)

The frame's **Smart search** and **More like this** need a vector (embedding) for each
photo. A Pi Zero is far too slow to make them, so this script does it on a PC with an
NVIDIA GPU and uploads them. It also works without a GPU, just much more slowly.

It uses **SigLIP 2** (`google/siglip2-base-patch16-224`), which understands many languages,
so searches like "pies na śniegu" work. The web GUI encodes search text in the browser with
the same model, so the Pi never runs a neural network.

## Setup (once)

Windows, with Python 3.11 installed. On Linux use `.venv/bin/python`.

```powershell
cd tools\embed
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install torch --index-url https://download.pytorch.org/whl/cu126
.venv\Scripts\python -m pip install -r requirements.txt
```

The first run downloads the model, about 1.5 GB, from Hugging Face.

## Use

```powershell
.venv\Scripts\python embed.py --pi http://192.168.1.29 --archive D:\Photos\frame
```

- The Pi lists the photos that have no vector yet, by SHA-1 fingerprint.
- The script looks for them in `--archive` (subfolders included, file names don't matter;
  `--archive` can be given more than once). Photos it can't find there are downloaded from
  the Pi, which works but is slower.
- It skips the letterbox bars, computes vectors on the GPU (about 130 photos/s on an
  RTX 3060) and uploads them.

Run it again after uploading new photos: it only does the new ones. A photo uploaded to the
frame gets its fingerprint within a minute or so. Right after installing, the Pi first
fingerprints the whole library at low priority (about 5 minutes for 4 GB on a Pi Zero), and
the script tells you if some photos aren't fingerprinted yet.

Other options:
- `--dry-run`: only report what would be done.
- `--replace`: drop the Pi's vectors and redo everything.
- `--query "zachód słońca"`: test a search from the command line.
- `--token`: needed if the frame was installed with `--token`.

The archive index (which local file has which fingerprint) is cached in `.cache/`, so later
runs don't re-read unchanged files.
