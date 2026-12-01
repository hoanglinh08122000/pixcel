"""Local Z-Image Turbo inference with the installed stable-diffusion.cpp runtime."""
import os
from pathlib import Path
import subprocess
import tempfile

from PIL import Image


MODEL = "z-image-turbo"
PROVIDER = "z_image"
FILES = {
    "cli": "sd-cli.exe",
    "diffusion": "models/diffusion_models/z_image_turbo-Q3_K.gguf",
    "llm": "models/text_encoders/Qwen3-4B-Instruct-2507-Q4_K_M.gguf",
    "vae": "models/vae/ae.safetensors",
}


def enabled(cfg):
    return cfg.get("z_image", {}).get("enabled") is True


def runtime_dir(cfg):
    return Path(os.environ.get("Z_IMAGE_RUNTIME") or cfg.get("z_image", {}).get("runtime_dir")
                or r"E:\webdich\zimage-runtime").resolve()


def setup_error(cfg):
    root = runtime_dir(cfg)
    missing = [name for name in FILES.values() if not (root / name).is_file()]
    if missing:
        return f"Z-Image thiếu {', '.join(missing)} trong {root}. Kiểm tra z_image.runtime_dir trong config.json."


def extra_refs(job):
    return list(dict.fromkeys([*job.get("refs", []), *("CHAR_" + c for c in job.get("chars", []))]))


def generate(cfg, prompt, base=None):
    root = runtime_dir(cfg)
    paths = {key: str(root / name) for key, name in FILES.items()}
    # The local Q3_K preset uses Euler / Simple at nine steps. Keep both
    # dimensions on the model's 16-pixel grid and match the project aspect.
    x, y = map(int, cfg.get("aspect_ratio", "16:9").split(":"))
    if min(x, y) <= 0:
        raise ValueError("aspect_ratio phải có hai số nguyên dương.")
    width, height = [max(1, round(64 * n / max(x, y))) * 16 for n in (x, y)]
    with tempfile.TemporaryDirectory(prefix="hoso-zimage-") as temp:
        prompt_file = Path(temp) / "prompt.txt"
        output = Path(temp) / "image.png"
        prompt_file.write_text(prompt, encoding="utf-8")
        command = [paths["cli"], "--diffusion-model", paths["diffusion"], "--llm", paths["llm"],
                   "--vae", paths["vae"], "--offload-to-cpu", "--mmap", "--steps", "9",
                   "--cfg-scale", "1", "--sampling-method", "euler", "--scheduler", "simple",
                   "--width", str(width), "--height", str(height), "--prompt-file", str(prompt_file),
                   "--output", str(output)]
        if base:
            command += ["--init-img", str(base.resolve()), "--strength", "0.65"]
        # Inherit stdout/stderr so the desk can stream native GPU progress.
        result = subprocess.run(command, cwd=temp)
        if result.returncode or not output.is_file():
            raise RuntimeError(f"Z-Image chưa xuất ảnh (sd-cli: {result.returncode}). Xem nhật ký GPU.")
        with Image.open(output) as image:
            return image.convert("RGB")
