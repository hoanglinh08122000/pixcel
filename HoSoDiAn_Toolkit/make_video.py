"""
Dựng clip pixel từ ảnh tĩnh bằng code (không dùng Veo).

Ví dụ:
  python make_video.py                    # dựng mọi cảnh còn thiếu clip
  python make_video.py --scenes S13,S14   # dựng lại vài cảnh
  python make_video.py --force            # dựng lại tất cả
  python make_video.py --roughcut         # ghép toàn bộ clip + giọng đọc thành bản dựng nháp

Hiệu ứng (khai báo trong effects_ep01.json, mục "fx"):
  lights  đèn/nến/đèn pin chập chờn (tự dò vùng sáng ấm)   mist   sương trôi sát đất
  smoke   khói hương bay lên            dust   bụi lơ lửng           sway / sway2  lá cây lay (nhẹ / mạnh)
  drip    nước nhỏ giọt                 ripple / ripple3  vòng nước loang (1 lần / 3 nhịp)
  glint   điểm sáng lấp lánh            cold   tông xanh lạnh khi có linh dị
  grain   hạt phim (hồi ức)             dim    tối dần             shake / shake_cut  rung khung (đầu cảnh / lúc chuyển ảnh)
Ngoài ra: "seq" (chuỗi ảnh và tỷ lệ thời lượng), "dialog" [tên, lời], "clue" (ô manh mối mới), "ui" (màn hình game).
"inscription" vẽ chữ lên vật trong cảnh, với vị trí tâm tính theo tỷ lệ khung hình.
"sharp" ở cấp tập giữ chi tiết ảnh gốc khi xuất 1080p và bỏ lớp sương, hạt phim tạo bằng code.
"""
import argparse, json, subprocess, sys, math, zlib
from pathlib import Path
from tempfile import TemporaryDirectory
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from episode import Episode

ROOT = Path(__file__).parent
CFG = json.load(open(ROOT / "config.json", encoding="utf-8"))
W, H = 320, 180          # lưới pixel gốc
OW, OH = 960, 540        # khung vẽ chữ (x3), ffmpeg phóng tiếp x2 lên 1920x1080
FW, FH = 1920, 1080
SEARCH = ["out/images", "assets/characters", "assets/locations", "assets/views", "assets/props"]
WARM = np.array([255, 170, 80], np.float32)


def font(size):
    for p in [ROOT / "assets/fonts/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/arialbd.ttf",
              "/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]:
        if Path(p).exists():
            return ImageFont.truetype(str(p), size)
    return ImageFont.load_default()


def image_path(img_id, episode=None):
    folders = [episode.out / "images", *SEARCH[1:]] if episode else SEARCH
    for d in folders:
        p = ROOT / d / f"{img_id}.png"
        if p.exists():
            return p
    raise FileNotFoundError(img_id)


def load(img_id, episode=None, *, sharp=False):
    with Image.open(image_path(img_id, episode)) as source:
        im = source.convert("RGB")
    if sharp:
        return np.asarray(im.resize((FW, FH), Image.Resampling.NEAREST), dtype=np.float32)
    if CFG.get("remove_corner_logo"):
        im = remove_logo(im)
    return np.array(im.resize((W, H), Image.BOX)).astype(np.float32)


def remove_logo(im):
    """Xóa logo ngôi sao góc phải dưới (chỉ cần với ảnh tải từ Flow/Gemini app)."""
    try:
        import cv2
    except ImportError:
        return im
    a = cv2.cvtColor(np.array(im), cv2.COLOR_RGB2BGR)
    h, w = a.shape[:2]
    m = np.zeros((h, w), np.uint8)
    cv2.circle(m, (int(w * 1247 / 1376), int(h * 640 / 768)), int(w * 33 / 1376), 255, -1)
    return Image.fromarray(cv2.cvtColor(cv2.inpaint(a, m, 7, cv2.INPAINT_TELEA), cv2.COLOR_BGR2RGB))


def box_blur(m, r):
    k = np.ones(2 * r + 1) / (2 * r + 1)
    m = np.apply_along_axis(lambda v: np.convolve(v, k, "same"), 0, m)
    return np.apply_along_axis(lambda v: np.convolve(v, k, "same"), 1, m)


class Scene:
    def __init__(self, img, seed, fx=None):
        self.base = img
        self.rng = np.random.default_rng(seed)
        height, width = img.shape[:2]
        self.scale = width // W
        if fx is None or any(name in fx for name in ("lights", "sway", "sway2", "glint")):
            r, g, b = img[..., 0], img[..., 1], img[..., 2]
            lum = 0.3 * r + 0.59 * g + 0.11 * b
            if fx is None or "lights" in fx:
                glow = ((lum > 150) & (r > b + 25)).astype(np.float32)
                self.light = np.clip(box_blur(glow, 3 * self.scale) * 3, 0, 1)
            if fx is None or "sway" in fx or "sway2" in fx:
                self.green = (g > r * 1.05) & (g > b * 0.95) & (lum < 170)
            if fx is None or "glint" in fx:
                self.bright = lum > np.percentile(lum, 97)
        self.yy, self.xx = np.ogrid[:height, :width]
        self.p_smoke = self.rng.random((26, 3))
        self.p_dust = self.rng.random((30, 3))
        self.p_drip = self.rng.random((5, 2))
        tile = self.rng.random((12, 40))
        self.mist_tile = np.array(Image.fromarray((tile * 255).astype(np.uint8)).resize((W, 36), Image.BICUBIC)) / 255.0
        bayer = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]) / 16.0
        self.bayer = np.tile(bayer, (H // 4 + 1, W // 4 + 1))[:H, :W]


def apply_fx(sc, img, fx, t, T, local_t):
    yy, xx = sc.yy, sc.xx
    scale = sc.scale
    width = img.shape[1]
    for f in fx:
        if f == "lights":
            fl = 0.8 + 0.12 * math.sin(2 * math.pi * 3 * t) + 0.08 * math.sin(2 * math.pi * 7.3 * t + 1)
            img += sc.light[..., None] * WARM * 0.35 * (fl - 0.8) * 4
        elif f in ("sway", "sway2"):
            amp = 1 if f == "sway" else 2
            off = np.round(amp * np.sin(2 * math.pi * 0.6 * t + yy * (0.22 / scale))).astype(int)
            idx = np.clip(xx + off * scale, 0, width - 1)
            srcg = np.take_along_axis(sc.green, idx, 1)
            rows, cols = np.nonzero(sc.green & srcg)
            img[rows, cols] = img[rows, idx[rows, cols]]
        elif f == "mist":
            shift = int(t * 8) % W
            band = np.zeros((H, W))
            band[114:150] = sc.mist_tile
            band = np.roll(band, shift, 1) * np.clip((yy - 110) / 30, 0, 1) * np.clip((176 - yy) / 20, 0, 1)
            dots = (band ** 2.2) * 0.9 > sc.bayer
            img[dots] = img[dots] * 0.75 + np.array([120, 135, 150]) * 0.25
        elif f == "smoke":
            for (px, py, ph) in sc.p_smoke:
                y = int((1 - ((py + t * 0.08 + ph) % 1)) * H * 0.8)
                x = int(px * W + 2 * math.sin(t * 2 + ph * 6))
                if 0 <= x < W and 0 <= y < H:
                    spot = img[y*scale:(y+1)*scale, x*scale:(x+1)*scale]
                    spot[:] = spot * 0.5 + np.array([190, 190, 185]) * 0.5
        elif f == "dust":
            for (px, py, ph) in sc.p_dust:
                x = int((px * W + t * 3) % W)
                y = int((py * H + 4 * math.sin(t + ph * 6)) % H)
                if (t * 2 + ph) % 1 > 0.3:
                    spot = img[y*scale:(y+1)*scale, x*scale:(x+1)*scale]
                    spot[:] = spot * 0.6 + np.array([220, 210, 180]) * 0.4
        elif f == "drip":
            for (px, ph) in sc.p_drip:
                x = int(px * W)
                y = int(((t * 0.9 + ph) % 1) * H)
                spot = img[y*scale:(y+2)*scale, x*scale:(x+1)*scale]
                spot[:] = spot * 0.4 + np.array([170, 200, 230]) * 0.6
        elif f in ("ripple", "ripple3"):
            cx, cy = W / 2, H / 2
            n = 1 if f == "ripple" else 3
            for k in range(n):
                start = T * (0.25 + 0.2 * k) if n == 3 else T * 0.5
                age = local_t - start
                if 0 < age < 1.6:
                    rad = 4 + age * 30
                    ring = np.abs(np.hypot(xx / scale - cx, (yy / scale - cy) * 1.4) - rad) < 0.8
                    fade = 1 - age / 1.6
                    img[ring] = img[ring] * (1 - 0.45 * fade) + np.array([150, 180, 210]) * 0.45 * fade
        elif f == "glint":
            ys, xs = np.nonzero(sc.bright)
            if len(ys):
                r = np.random.default_rng(int(t * 4))
                for i in r.choice(len(ys), min(6, len(ys)), replace=False):
                    img[ys[i], xs[i]] = [255, 255, 235]
        elif f == "cold":
            g = img.mean(axis=2, keepdims=True)
            img[:] = (img * 0.55 + g * 0.45) * np.array([0.82, 0.95, 1.18])
        elif f == "grain":
            img += np.random.default_rng(int(t * 12)).normal(0, 6, img.shape)
        elif f == "dim":
            img *= max(0.25, 1 - 0.6 * local_t / T)
    return img


def shake_offset(t):
    return int(round(2 * math.sin(t * 90))), int(round(1 * math.cos(t * 70)))


def draw_box(d, x0, y0, x1, y1):
    d.rectangle([x0, y0, x1, y1], fill=(18, 22, 40))
    d.rectangle([x0, y0, x1, y1], outline=(230, 220, 190), width=3)
    d.rectangle([x0 + 6, y0 + 6, x1 - 6, y1 - 6], outline=(110, 100, 80), width=2)


def wrap(text, f, maxw, d):
    words, lines, cur = text.split(), [], ""
    for w_ in words:
        test = (cur + " " + w_).strip()
        if d.textlength(test, font=f) <= maxw:
            cur = test
        else:
            lines.append(cur)
            cur = w_
    if cur:
        lines.append(cur)
    return lines


def overlay(frame, e, local_t, T):
    im = Image.fromarray(frame)
    d = ImageDraw.Draw(im)
    cps = CFG.get("text_chars_per_sec", 30)
    if e.get("dialog"):
        name, text = e["dialog"]
        shown = text[: int(local_t * cps)]
        f, fn = font(24), font(22)
        draw_box(d, 40, 380, OW - 40, OH - 24)
        d.rectangle([60, 360, 60 + d.textlength(name, font=fn) + 30, 396], fill=(120, 40, 30), outline=(230, 220, 190), width=2)
        d.text((75, 365), name, font=fn, fill=(255, 235, 200))
        for i, line in enumerate(wrap(shown, f, OW - 140, d)[:3]):
            d.text((70, 410 + i * 34), line, font=f, fill=(245, 240, 225))
    if e.get("clue") and local_t > 0.4:
        f = font(22)
        txt = "MANH MỐI MỚI: " + e["clue"]
        wdt = d.textlength(txt, font=f) + 50
        slide = min(1, (local_t - 0.4) / 0.25)
        x0 = int(OW - wdt * slide - 20)
        draw_box(d, x0, 24, x0 + wdt, 74)
        d.text((x0 + 25, 36), txt, font=f, fill=(255, 220, 120))
    inscription = e.get("inscription")
    if inscription and local_t >= inscription["start"]:
        x, y = inscription["position"]
        d.text((round(x * OW), round(y * OH)), inscription["text"],
               font=font(inscription["size"]), fill=(59, 37, 24), anchor="mm")
    return np.array(im)


def ui_frame(e, local_t):
    u = e["ui"]
    if u["style"] == "black":
        return np.zeros((OH, OW, 3), dtype=np.uint8)
    im = Image.new("RGB", (OW, OH), (10, 12, 22))
    d = ImageDraw.Draw(im)
    cps = CFG.get("text_chars_per_sec", 30)
    if u["style"] == "title":
        ft, fs = font(64), font(30)
        tw = d.textlength(u["title"], font=ft)
        d.text(((OW - tw) / 2, 190), u["title"], font=ft, fill=(230, 60, 50))
        sub = u.get("sub", "")[: int(max(0, local_t - 0.6) * cps)]
        sw = d.textlength(u.get("sub", ""), font=fs)
        d.text(((OW - sw) / 2, 290), sub, font=fs, fill=(235, 225, 200))
    else:
        draw_box(d, 60, 50, OW - 60, OH - 50)
        ft, fl = font(40 if u["style"] != "end" else 36), font(24 if u["style"] != "end" else 20)
        tw = d.textlength(u["title"], font=ft)
        d.text(((OW - tw) / 2, 90), u["title"], font=ft, fill=(255, 210, 110) if u["style"] != "end" else (230, 60, 50))
        budget = int(max(0, local_t - u.get("text_delay", 0)) * cps)
        y = 180
        for line in u.get("lines", []):
            shown = line[: max(0, budget)]
            budget -= len(line)
            for sub in wrap(shown, fl, OW - 200, d) if shown else []:
                d.text((100, y), sub, font=fl, fill=(240, 235, 220))
                y += 38
            y += 14
    return np.array(im)


def render(e, fps, out, episode=None, *, sharp=False):
    T = float(e["duration"])
    n = max(1, int(round(T * fps)))
    seq = e.get("seq", [])
    fx = e.get("fx", [])
    has_overlay = any(e.get(key) for key in ("dialog", "clue", "inscription"))
    if sharp:
        fx = [name for name in fx if name not in {"mist", "grain"}]
    scale_filter = f"scale={FW}:{FH}:flags=neighbor,setsar=1,fps=24"
    ffmpeg = ["ffmpeg", "-v", "error", "-y"]
    encode = ["-c:v", "libx264", "-crf", "12" if sharp else "18", "-pix_fmt", "yuv420p"]
    if sharp:
        ffmpeg += ["-filter_threads", "1"]
        encode += ["-threads", "2"]
    if sharp and len(seq) == 1 and not (fx or has_overlay or e.get("ui") or e.get("fade_in")):
        source = image_path(seq[0][0], episode)
        subprocess.run([*ffmpeg, "-loop", "1", "-framerate", "1", "-i", str(source),
                        "-vf", scale_filter, "-t", f"{n / fps:.9f}", *encode, str(out)], check=True)
        return

    scenes = []
    if "ui" not in e:
        acc = 0
        for img_id, frac in seq:
            frame = load(img_id, episode, sharp=sharp)
            scene = Scene(frame, seed=zlib.crc32(img_id.encode()) % 1000, fx=fx)
            scenes.append((acc, acc + frac, scene))
            acc += frac
    width, height = (FW, FH) if sharp else (OW, OH)
    video_filter = "fps=24" if sharp else scale_filter
    cmd = [*ffmpeg, "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{width}x{height}",
           "-r", str(fps), "-i", "-", "-vf", video_filter, *encode, str(out)]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    for i in range(n):
        lt = i / fps
        if "ui" in e:
            frame = ui_frame(e, lt)
            if sharp:
                frame = np.asarray(Image.fromarray(frame).resize((FW, FH), Image.Resampling.NEAREST))
        else:
            u = lt / T
            idx = next((k for k, (a, b, _) in enumerate(scenes) if a <= u < b), len(scenes) - 1)
            a, b, sc = scenes[idx]
            img = apply_fx(sc, sc.base.copy(), fx, lt, T, lt) if fx else sc.base
            dx = dy = 0
            if "shake" in fx and lt < 0.4:
                dx, dy = shake_offset(lt)
            if "shake_cut" in fx and idx > 0 and 0 <= (u - a) * T < 0.4:
                dx, dy = shake_offset(lt)
            if dx or dy:
                img = np.roll(img, (dy * sc.scale, dx * sc.scale), axis=(0, 1))
            frame = np.clip(img, 0, 255).astype(np.uint8)
            if sharp and has_overlay:
                layer = overlay(np.zeros((OH, OW, 4), dtype=np.uint8), e, lt, T)
                layer = Image.fromarray(layer).resize((FW, FH), Image.Resampling.NEAREST)
                picture = Image.fromarray(frame)
                picture.paste(layer, mask=layer.getchannel("A"))
                frame = np.asarray(picture)
            elif not sharp:
                frame = np.asarray(Image.fromarray(frame).resize((OW, OH), Image.Resampling.NEAREST))
                if has_overlay:
                    frame = overlay(frame, e, lt, T)
        if e.get("fade_in") and lt < 0.5:
            frame = (frame * (lt / 0.5)).astype(np.uint8)
        p.stdin.write(frame.tobytes())
    p.stdin.close()
    if p.wait():
        raise subprocess.CalledProcessError(p.returncode, cmd)


def clip_matches_duration(clip, duration, fps):
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=duration", "-of", "csv=p=0", str(clip)],
                           capture_output=True, text=True)
    try:
        expected = max(1, round(duration * fps)) / fps
        return probe.returncode == 0 and abs(float(probe.stdout) - expected) <= 0.5 / 24 + 1e-6
    except ValueError:
        return False


def roughcut(clips, episode=None, *, copy_narration=False, clip_durations=None):
    episode = episode or Episode(ROOT)
    out = episode.draft
    audio = episode.narration(CFG)
    with TemporaryDirectory(dir=out.parent) as folder:
        stage = Path(folder)
        lst = stage / "list.txt"
        entries = []
        for i, clip in enumerate(clips):
            entries.append(f"file '../clips/{clip.name}'\n")
            if clip_durations is not None:
                entries.append(f"duration {clip_durations[i]:.6f}\n")
        concat = "".join(entries)
        lst.write_text(concat, encoding="utf-8")
        cmd = ["ffmpeg", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst)]
        if audio.exists():
            cmd += ["-i", str(audio), "-map", "0:v", "-map", "1:a"]
            cmd += ["-c:a", "copy"] if copy_narration else ["-c:a", "aac", "-b:a", "192k"]
        if copy_narration:
            cmd += ["-movflags", "+faststart"]
        subprocess.run([*cmd, "-c:v", "copy", str(stage / out.name)], check=True)
        (stage / out.name).replace(out)
        lst.write_text(concat.replace("file '../clips/", "file '"), encoding="utf-8")
        lst.replace(out.parent / "clips/list.txt")
    print("Bản dựng nháp:", out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", default="ep01")
    ap.add_argument("--effects")
    ap.add_argument("--scenes")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--roughcut", action="store_true")
    a = ap.parse_args()
    try:
        episode = Episode(ROOT, a.episode)
    except ValueError as exc:
        ap.error(str(exc))
    effects_path = episode.home / a.effects if a.effects else episode.effects
    if not effects_path.is_file():
        ap.error(f"Không tìm thấy phân cảnh của {episode.id}.")
    spec = json.loads(effects_path.read_text(encoding="utf-8"))
    if a.roughcut and not spec["scenes"]:
        ap.error("Thêm ít nhất một cảnh trước khi dựng bản nháp.")
    fps = spec.get("fps", 12)
    sharp = spec.get("sharp", False)
    effects_updated = effects_path.stat().st_mtime_ns
    outdir = episode.out / "clips"
    outdir.mkdir(parents=True, exist_ok=True)
    want = {s.strip() for s in a.scenes.split(",")} if a.scenes else None
    clips, missing = [], []
    for e in spec["scenes"]:
        out = outdir / f"{e['scene']}.mp4"
        clips.append(out)
        selected = want is not None and e["scene"] in want
        if want and not selected and not a.roughcut:
            continue
        if out.exists() and not selected and not (a.force and not want):
            if not a.roughcut:
                continue
        try:
            if out.exists() and a.roughcut and not selected and not (a.force and not want):
                sources = [image_path(img_id, episode) for img_id, _ in e.get("seq", [])]
                rendered = out.stat().st_mtime_ns
                if (effects_updated <= rendered and all(source.stat().st_mtime_ns <= rendered for source in sources)
                        and clip_matches_duration(out, e["duration"], fps)):
                    continue
            with TemporaryDirectory(dir=outdir) as folder:
                staged = Path(folder) / out.name
                render(e, fps, staged, episode, sharp=sharp)
                staged.replace(out)
            print(f"[OK] {e['scene']} ({e['duration']}s)")
        except FileNotFoundError as err:
            missing.append(f"{e['scene']} (thiếu ảnh {err})")
            print(f"[BỎ QUA] {e['scene']}: thiếu ảnh {err}")
    if missing:
        print(f"\n{len(missing)} cảnh chưa dựng được vì thiếu ảnh.")
    if a.roughcut:
        if missing:
            sys.exit("Chưa thể ghép bản nháp đủ cảnh: " + ", ".join(missing))
        copy_narration = spec.get("copy_narration", False)
        # MP4 rounds container durations to milliseconds. Supply frame durations
        # when they are exact at the 24 fps output rate to avoid accumulating drift.
        clip_durations = None
        if copy_narration and 24 % fps == 0:
            clip_durations = [max(1, round(scene["duration"] * fps)) / fps for scene in spec["scenes"]]
        roughcut(clips, episode, copy_narration=copy_narration, clip_durations=clip_durations)


if __name__ == "__main__":
    main()
