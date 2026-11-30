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

## People (faces)

The same run also finds and groups faces for the frame's **People** tab, if the two face
models are in `models/` (both from the OpenCV model zoo, Apache-2.0):

```powershell
mkdir models
curl.exe -L -o models\face_detection_yunet_2023mar.onnx https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx
curl.exe -L -o models\face_recognition_sface_2021dec.onnx https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx
```

The face fingerprints stay on this PC in `.cache/faces.npz`. The frame gets only where each face
is, its group and a small face picture. `--faces-only` runs just this part, and `--no-faces`
skips it.

## Map

After vectors and faces, the same run lays out the frame's **Map**: t-SNE in 2D and 3D on the
GPU, plus each photo's 6 nearest neighbours, written in PyTorch (`mapper.py`), with no extra
packages. New photos are placed next to their nearest neighbours; `--map-rebuild` lays out
everything again, `--map-only` runs just this step, and `--no-map` skips it. The last layout
is kept in `.cache/map.npz`.

## Map video (MP4)

`video.py` renders a flight through the 3D map as an MP4 on this PC, with ffmpeg (H.264). The
frame only sends its map data once (~14 MB, cached in `.cache/video/`).

```powershell
.venv\Scripts\python video.py --pi http://192.168.1.29                                   # 45 s, 1080p
.venv\Scripts\python video.py --pi http://192.168.1.29 --query "plaża o zachodzie" --matches 80
.venv\Scripts\python video.py --pi http://192.168.1.29 --like 20120708.0.0052min.jpg --others hide
```

The flight: orbit around the cloud, dive into the densest cluster (or the best match), visit
photos up close (nearest neighbours, or the best matches in a short route), pull back out.

| Option | |
|---|---|
| `--query "text"` | photos matching the text (any language), encoded with the same model as the GUI's search |
| `--like name.jpg` | photos similar to that photo |
| `--matches 60` | how many best matches count |
| `--others dim/hide/show` | what happens to the rest of the cloud (default: dimmed) |
| `--hops 7` | photos visited up close |
| `--seconds`, `--fps`, `--size 1080x1920` | length, smoothness, format (vertical for phones, 3840x2160 for 4K) |
| `--title`, `--photo-size`, `--crf 26` | opening text, picture size, quality vs. file size |
| `--preview` | 6 still frames as JPEGs instead of a video |

Videos go to `out/` in the project (not in git) unless you pass `--out`.

## One-click updates: the helper

Leave the helper running and you never have to type the command again. It waits quietly
(one small request to the frame every ~25 s, ~33 MB of RAM, nothing on the GPU), and when you
press **Add them now** in the frame's GUI on this PC, it runs the update above in a separate
process, which frees its memory when it's done.

1. Create `helper-settings.cmd` next to `frame-helper.cmd`, with your addresses:
   ```
   set FRAME=http://192.168.1.29
   set ARCHIVE=D:\Photos\frame
   ```
2. Double-click `frame-helper.cmd`. It runs in the background without a window; its log is
   `.cache\helper.log`.
3. To start it at login: press Win+R, type `shell:startup`, and put a shortcut to
   `frame-helper.cmd` in the folder that opens.

The button appears only in browsers on this PC. Add `--auto` to the command in
`frame-helper.cmd` to add new photos by itself, without the button. To stop the helper, end
`pythonw.exe` in Task Manager.

Other options:
- `--dry-run`: only report what would be done.
- `--replace`: drop the Pi's vectors and redo everything.
- `--query "zachód słońca"`: test a search from the command line.
- `--token`: needed if the frame was installed with `--token`.

The archive index (which local file has which fingerprint) is cached in `.cache/`, so later
runs don't re-read unchanged files.
