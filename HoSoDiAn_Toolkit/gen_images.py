"""
Tạo ảnh cho Hồ Sơ Dị Án bằng Gemini API (Nano Banana).

Ví dụ:
  python gen_images.py --dry-run                 # xem danh sách việc và chi phí ước tính, không gọi API
  python gen_images.py --only assets             # tạo nhân vật, địa điểm, góc cận, đạo cụ còn thiếu
  python gen_images.py --only scenes --ids S01,S02
  python gen_images.py --only scenes --from S13 --to S24
  python gen_images.py --force --ids S14         # tạo lại một cảnh
  python gen_images.py --review                  # ghép ảnh đã tạo thành bảng xem nhanh
  python gen_images.py --list-models             # liệt kê model ảnh mà API key của bạn dùng được
"""
import argparse, json, os, re, sys, time, csv
import base64
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from PIL import Image, ImageDraw, ImageFont
from episode import Episode
import codex_imagegen
import shopaikey
import z_image

ROOT = Path(__file__).parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
ASSET_DIRS = {"char": "assets/characters", "loc": "assets/locations", "view": "assets/views", "prop": "assets/props"}
SEARCH = ["out/images", "assets/characters", "assets/locations", "assets/views", "assets/props"]


def find_image(img_id, episode=None):
    folders = [episode.out / "images", *ASSET_DIRS.values()] if episode else SEARCH
    for d in folders:
        p = ROOT / d / f"{img_id}.png"
        if p.exists():
            return p
    return None


def out_path(job, episode=None):
    if job["kind"] == "scene":
        out = episode.out if episode else ROOT / "out"
        return out / "images" / f"{job['id']}.png"
    return ROOT / ASSET_DIRS[job["kind"]] / f"{job['id']}.png"


def build_contents(job, roles, episode=None):
    """Ảnh gốc đặt đầu tiên, sau đó ảnh tham chiếu và bảng nhân vật; kèm câu giải thích thứ tự ảnh."""
    images, notes = [], []
    if job.get("base"):
        p = find_image(job["base"], episode)
        if not p:
            raise FileNotFoundError(f"thiếu ảnh gốc {job['base']}")
        images.append(Image.open(p).convert("RGB"))
        notes.append(f"Image {len(images)} is the scene to edit.")
    for r in job.get("refs", []):
        p = find_image(r, episode)
        if not p:
            raise FileNotFoundError(f"thiếu ảnh tham chiếu {r}")
        images.append(Image.open(p).convert("RGB"))
        notes.append(f"Image {len(images)} is a reference image ({r}).")
    for c in job.get("chars", []):
        p = find_image(f"CHAR_{c}", episode)
        if not p:
            raise FileNotFoundError(f"thiếu bảng nhân vật CHAR_{c}")
        images.append(Image.open(p).convert("RGB"))
        notes.append(f"Image {len(images)} is the character reference sheet of {roles.get(c, c)}; keep this character's face, body and clothes exactly consistent with it, and draw the character only once.")
    text = (" ".join(notes) + " " if notes else "") + job["prompt"]
    return images + [text]


class UnconfirmedGeneration(RuntimeError):
    """The provider may have processed this image even though the call failed."""


def encode_png(image):
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def generate(client, model, contents, *, provider="google"):
    from google.genai import errors, types
    http_options = None
    if provider == "shopaikey_native" and len(contents) > 1:
        images, prompt = contents[:-1], contents[-1]
        # Use the REST field names for image parts sent through the proxy.
        parts = [{"inlineData": {"mimeType": "image/png", "data": encode_png(image)}} for image in images]
        parts.append({"text": prompt})
        http_options = types.HttpOptions(extra_body={"contents": [{"role": "user", "parts": parts}]})
        contents = [prompt]
    config = types.GenerateContentConfig(
        http_options=http_options,
        response_modalities=["IMAGE"],
        image_config=types.ImageConfig(aspect_ratio=CFG.get("aspect_ratio", "16:9"),
                                       image_size=CFG.get("shopaikey", {}).get("image_size", "1K")),
    )
    try:
        resp = client.models.generate_content(model=model, contents=contents, config=config)
    except errors.APIError as exc:
        if exc.code in (408, 504):
            raise UnconfirmedGeneration(f"Hết thời gian chờ từ nhà cung cấp (HTTP {exc.code}).") from exc
        raise
    except Exception as exc:
        raise UnconfirmedGeneration(f"Chưa nhận được kết quả từ nhà cung cấp ({type(exc).__name__}: {exc}).") from exc
    for cand in resp.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            if getattr(part, "inline_data", None) and part.inline_data.data:
                return Image.open(BytesIO(part.inline_data.data)).convert("RGB")
    reason = getattr(resp, "prompt_feedback", None)
    raise RuntimeError(f"API không trả ảnh (có thể bị bộ lọc chặn): {reason}")


def generate_rest(model, contents, provider="shopaikey_rest"):
    """Create one image through the selected ShopAIKey image endpoint."""
    import requests
    c = CFG["shopaikey"]
    key = shopaikey.credential(ROOT, CFG)
    if not key:
        sys.exit("Chưa cấu hình SHOPAIKEY_API_KEY (xem README).")
    images, prompt = contents[:-1], contents[-1]
    is_openai = provider == "shopaikey_openai"
    limit = 4 if is_openai else shopaikey.NANO_LIMITS.get(model, 5)
    if len(images) > limit:
        raise ValueError(f"Model chỉ hỗ trợ tối đa {limit} ảnh tham chiếu.")
    urls = ["data:image/png;base64," + encode_png(image) for image in images]
    ratio = CFG.get("aspect_ratio", "16:9")
    body = {"model": model, "prompt": prompt, "size": ratio, "format": "png"}
    if not is_openai:
        body["response_format"] = "b64_json"
        if model != "nano-banana":
            body["imageSize"] = c.get("image_size", "1K")
    if urls:
        body["image_urls"] = urls
    route = "/images/openai/generations" if is_openai else "/images/google/generations"
    r = requests.post(c["base_url"].rstrip("/") + route,
                      headers={"Authorization": f"Bearer {key}"}, json=body,
                      timeout=c.get("timeout_sec", 300), allow_redirects=False)
    if r.status_code != 200:
        try:
            error = r.json().get("error", {})
            message = error.get("message", "") if isinstance(error, dict) else ""
        except (ValueError, AttributeError):
            message = ""
        if isinstance(message, str) and shopaikey.unavailable_model(message) == model:
            raise RuntimeError(message)
        raise RuntimeError(f"ShopAIKey trả về HTTP {r.status_code} cho model {model}.")
    item = (r.json().get("data") or [{}])[0]
    if item.get("b64_json"):
        return Image.open(BytesIO(base64.b64decode(item["b64_json"]))).convert("RGB")
    if item.get("url"):
        download = requests.get(item["url"], timeout=120)
        download.raise_for_status()
        return Image.open(BytesIO(download.content)).convert("RGB")
    raise RuntimeError("ShopAIKey không trả về ảnh.")


def scene_num(i):
    m = re.match(r"S(\d+)", i)
    return int(m.group(1)) if m else -1


def select(jobs, a):
    sel = []
    if a.only in ("assets", "all"):
        sel += jobs["assets"]
    if a.only in ("scenes", "all"):
        sel += jobs["scenes"]
    if a.ids:
        want = {x.strip() for x in a.ids.split(",")}
        sel = [j for j in sel if j["id"] in want or j["id"].split("_")[0] in want]
    if a.from_ or a.to:
        lo = scene_num(a.from_) if a.from_ else 0
        hi = scene_num(a.to) if a.to else 999
        sel = [j for j in sel if j["kind"] != "scene" or lo <= scene_num(j["id"]) <= hi]
    return sel


def review(episode=None):
    episode = episode or Episode(ROOT)
    imgs = sorted((episode.out / "images").glob("S*.png"))
    if not imgs:
        print("Chưa có ảnh cảnh nào trong out/images")
        return
    tw, th, cols = 384, 216, 4
    for page in range(0, len(imgs), 16):
        chunk = imgs[page:page + 16]
        rows = (len(chunk) + cols - 1) // cols
        sheet = Image.new("RGB", (tw * cols, (th + 24) * rows), (20, 20, 24))
        d = ImageDraw.Draw(sheet)
        for k, p in enumerate(chunk):
            x, y = (k % cols) * tw, (k // cols) * (th + 24)
            sheet.paste(Image.open(p).convert("RGB").resize((tw, th)), (x, y + 24))
            d.text((x + 6, y + 5), p.stem, fill=(240, 220, 120))
        out = episode.out / f"review_{page // 16 + 1:02d}.png"
        sheet.save(out)
        print("Đã tạo", out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", default="ep01")
    ap.add_argument("--jobs")
    ap.add_argument("--only", choices=["assets", "scenes", "all"], default="all")
    ap.add_argument("--ids")
    ap.add_argument("--from", dest="from_")
    ap.add_argument("--to")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    default_provider, _ = shopaikey.default_model(CFG)
    ap.add_argument("--model")
    providers = ["google", "shopaikey_native", "shopaikey_rest", "shopaikey_openai", codex_imagegen.PROVIDER]
    if z_image.enabled(CFG):
        providers.append(z_image.PROVIDER)
        ap.add_argument("--z-image-base-only", action="store_true", help="Cho phép Z-Image bỏ qua refs và chars, chỉ dùng prompt và base.")
    ap.add_argument("--provider", choices=providers, default=default_provider)
    ap.add_argument("--price-per-image", type=float)
    ap.add_argument("--review", action="store_true")
    ap.add_argument("--list-models", action="store_true")
    a = ap.parse_args()
    try:
        episode = Episode(ROOT, a.episode)
    except ValueError as exc:
        ap.error(str(exc))

    if a.review:
        return review(episode)

    local = a.provider == z_image.PROVIDER
    codex = a.provider == codex_imagegen.PROVIDER
    if codex:
        a.model = a.model or codex_imagegen.MODEL
    if codex != (a.model == codex_imagegen.MODEL):
        ap.error("Chọn --provider codex_imagegen để dùng model codex-imagegen.")
    if not a.model:
        a.model = z_image.MODEL if local else shopaikey.default_model({**CFG, "provider": a.provider})[1]
    if not z_image.enabled(CFG) and (local or a.model == z_image.MODEL):
        ap.error("Z-Image đang tắt. Chọn nhà cung cấp và model khác để tạo ảnh.")
    if local and a.model != z_image.MODEL:
        ap.error(f"Z-Image chỉ dùng model {z_image.MODEL}.")
    if (local or codex) and a.list_models:
        print(a.model)
        return
    jobs_path = episode.home / a.jobs if a.jobs else episode.jobs
    if not jobs_path.is_file():
        ap.error(f"Không tìm thấy danh sách ảnh của {episode.id}.")
    jobs = json.loads(jobs_path.read_text(encoding="utf-8"))
    if episode.id != "ep01" and not a.jobs:
        shared = json.loads((episode.root / "jobs_ep01.json").read_text(encoding="utf-8"))
        assets = {item["id"]: item for item in shared["assets"] + jobs["assets"]}
        jobs["assets"] = list(assets.values())
    sel = select(jobs, a)
    todo = [j for j in sel if a.force or not out_path(j, episode).exists()]
    price = CFG.get("price_per_image_usd", 0) if a.price_per_image is None else a.price_per_image
    if local or codex:
        price = 0
    if shopaikey.price_number(price) is None:
        ap.error("Đơn giá phải là số không âm.")
    total = len(todo) * price
    estimate = f"{total:.2f}" if a.price_per_image is None else f"{total:.6f}".rstrip("0").rstrip(".")
    print(f"Model: {a.model} | Việc được chọn: {len(sel)} | Cần tạo: {len(todo)} | Ước tính: ~${estimate}")
    if codex:
        print("Dùng hạn mức tài khoản Codex CLI. Dự toán USD ở đây chỉ tính phí nhà cung cấp ảnh qua API.")

    if local:
        extra = [f"{j['id']} ({', '.join(z_image.extra_refs(j))})" for j in todo if z_image.extra_refs(j)]
        if extra:
            print("Z-Image chỉ dùng prompt và ảnh nền. Tham chiếu bổ sung: " + "; ".join(extra))
            if not a.z_image_base_only and not a.dry_run:
                ap.error("Dùng --z-image-base-only nếu đồng ý bỏ qua các tham chiếu bổ sung.")
        problem = z_image.setup_error(CFG)
        if problem and todo:
            if not a.dry_run:
                ap.error(problem)
            print(problem)

    if a.dry_run:
        for j in todo:
            deps = [x for x in [j.get("base")] + j.get("refs", []) + [f"CHAR_{c}" for c in j.get("chars", [])] if x]
            if local:
                deps = [j["base"]] if j.get("base") else []
            missing = [x for x in deps if not find_image(x, episode) and x not in {t["id"] for t in todo}]
            flag = f"  <-- THIẾU: {', '.join(missing)}" if missing else ""
            print(f"  {j['id']:<16} base={j.get('base') or '-':<14} chars={','.join(j.get('chars', [])) or '-'}{flag}")
        return

    provider = a.provider
    client = None
    key = None
    if provider in ("google", "shopaikey_native"):
        from google import genai
        from google.genai import types
        if provider == "google":
            key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            if not key:
                sys.exit("Chưa đặt biến môi trường GEMINI_API_KEY (xem README).")
            client = genai.Client(api_key=key)
        else:
            c = CFG["shopaikey"]
            key = shopaikey.credential(ROOT, CFG)
            if not key:
                sys.exit("Chưa cấu hình SHOPAIKEY_API_KEY (xem README).")
            timeout_sec = c.get("timeout_sec", 300)
            client = genai.Client(api_key=key, http_options=types.HttpOptions(
                base_url=c["base_url"], api_version=c.get("api_version", "v1beta"),
                timeout=max(1, round(timeout_sec * 1000)),
            ))
            if not a.list_models:
                print(f"ShopAIKey · thời gian chờ phản hồi khi kết nối im lặng: {timeout_sec} giây.", flush=True)
    elif a.list_models:
        print("Chế độ REST không hỗ trợ liệt kê model; xem danh sách tại trang Models của ShopAIKey.")
        return

    if a.list_models:
        for m in client.models.list():
            if "image" in m.name or "banana" in m.name:
                print(m.name)
        return

    log = episode.out / "gen_log.csv"
    if provider.startswith("shopaikey_") and not key:
        key = shopaikey.credential(ROOT, CFG)
    price_detail = json.dumps({"model": a.model, "unit_price": price}) if local or codex or a.price_per_image is not None else ""
    log.parent.mkdir(parents=True, exist_ok=True)
    new_log = not log.exists()
    with open(log, "a", newline="", encoding="utf-8") as lf:
        w = csv.writer(lf)
        if new_log:
            w.writerow(["time", "id", "status", "seconds", "detail"])
        ok = fail = 0
        no_channel = False
        for index, j in enumerate(todo, start=1):
            t0 = time.time()
            print(f"[{index}/{len(todo)}] Đang tạo {j['id']} bằng {a.model}…", flush=True)
            for attempt in range(1, 4):
                try:
                    if local:
                        base = find_image(j["base"], episode) if j.get("base") else None
                        if j.get("base") and not base:
                            raise FileNotFoundError(f"thiếu ảnh gốc {j['base']}")
                        img = z_image.generate(CFG, j["prompt"], base)
                    else:
                        contents = build_contents(j, jobs.get("roles", {}), episode)
                        if codex:
                            img = codex_imagegen.generate(contents, CFG.get("aspect_ratio", "16:9"))
                        elif provider in ("shopaikey_rest", "shopaikey_openai"):
                            img = generate_rest(a.model, contents, provider)
                        else:
                            img = generate(client, a.model, contents, provider=provider)
                    p = out_path(j, episode)
                    p.parent.mkdir(parents=True, exist_ok=True)
                    with TemporaryDirectory(prefix=".image-", dir=p.parent) as folder:
                        staged = Path(folder) / p.name
                        img.save(staged)
                        staged.replace(p)
                    ok += 1
                    print(f"[OK]   {j['id']} ({time.time() - t0:.0f}s)")
                    w.writerow([time.strftime("%F %T"), j["id"], "ok", round(time.time() - t0), price_detail])
                    break
                except FileNotFoundError as e:
                    fail += 1
                    print(f"[BỎ QUA] {j['id']}: {e}")
                    w.writerow([time.strftime("%F %T"), j["id"], "missing", 0, str(e)])
                    break
                except Exception as e:
                    message = str(e).replace(key, "[ĐÃ ẨN]") if key else str(e)
                    if codex:
                        print(f"[LỖI] {j['id']}: {message} Dừng lô Codex ImageGen.")
                        w.writerow([time.strftime("%F %T"), j["id"], "error", round(time.time() - t0), message[:300]])
                        return 1
                    if isinstance(e, UnconfirmedGeneration):
                        print(f"[LỖI] {j['id']}: {message} Dừng lô. Kiểm tra lịch sử nhà cung cấp trước khi tạo lại.")
                        w.writerow([time.strftime("%F %T"), j["id"], "error", round(time.time() - t0), message[:300]])
                        return 1
                    no_channel = (provider.startswith("shopaikey_")
                                  and shopaikey.unavailable_model(message) == a.model)
                    if local or no_channel or attempt == 3:
                        fail += 1
                        print(f"[LỖI]  {j['id']}: {message}")
                        w.writerow([time.strftime("%F %T"), j["id"], "error", round(time.time() - t0), message[:300]])
                        break
                    else:
                        print(f"{j['id']} · lần {attempt} gặp lỗi: {message}. Thử lại sau {5 * attempt} giây.", flush=True)
                        time.sleep(5 * attempt)
            lf.flush()
            if no_channel:
                print("ShopAIKey không có kênh cho model này trong gói hiện tại. Chọn model khác thuộc gói hoặc đổi gói của key.")
                break
            if not (local or codex):
                time.sleep(CFG.get("delay_between_calls_sec", 1))
    print(f"Xong: {ok} ảnh mới, {fail} lỗi/bỏ qua. Chạy 'python gen_images.py --review' để xem nhanh.")
    if no_channel or ((local or codex) and fail):
        return 1


if __name__ == "__main__":
    sys.exit(main())
