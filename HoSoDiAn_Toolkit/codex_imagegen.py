"""Run Codex's built-in image tool using the local signed-in CLI."""
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import UUID

from PIL import Image

PROVIDER = "codex_imagegen"
MODEL = "codex-imagegen"


def executable():
    if os.name == "nt":
        return shutil.which("codex.exe") or shutil.which("codex.cmd")
    return shutil.which("codex")


def diagnostic(events, stderr=""):
    # Prefer the actual provider error over a progress message. Do not expose
    # the complete CLI transcript (which may contain the prompt or credentials).
    messages = []
    for event in reversed(events):
        error = event.get("error") or {}
        if isinstance(error, dict) and error.get("message"):
            messages.append(error["message"])
        if event.get("type") == "error" and event.get("message"):
            messages.append(event["message"])
    for event in reversed(events):
        item = event.get("item") or {}
        if item.get("type") == "agent_message" and item.get("text"):
            messages.append(item["text"])
            break
    if not messages:
        messages = [line for line in stderr.splitlines() if "error" in line.lower()][-1:]
    message = " ".join(str(messages[0]).split()) if messages else ""
    message = re.sub(r"(?i)bearer\s+\S+|(?:sk-|AIza)[\w-]+", "[ĐÃ ẨN]", message)
    return message[:600]


def generated_image(events, home, stderr=""):
    thread_id = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"), None)
    try:
        thread = str(UUID(thread_id or ""))
    except ValueError:
        raise RuntimeError("Codex chưa trả mã phiên tạo ảnh.") from None
    directory = home / "generated_images" / thread
    images = list(directory.glob("*.png"))
    if len(images) != 1:
        reason = diagnostic(events, stderr)
        raise RuntimeError(f"Phiên {thread} có {len(images)} ảnh PNG. {reason}".strip())
    with Image.open(images[0], formats=["PNG"]) as image:
        return image.convert("RGB")


def generation_prompt(brief, aspect_ratio, reference_count):
    if reference_count:
        inputs = (f"Use all {reference_count} images attached to this conversation as visual inputs "
                  "to the image generation tool, in the order and roles described in the brief. ")
        if reference_count <= 5:
            inputs += (f"Pass num_last_images_to_include={reference_count} in the tool call. "
                       "Omit referenced_image_paths.")
        else:
            files = ", ".join(f"ref-{i}.png" for i in range(1, reference_count + 1))
            inputs += (f"Pass the attached files from the current working directory via referenced_image_paths, "
                       f"in this order: {files}. Omit num_last_images_to_include.")
        inputs += " If any required image is inaccessible, report which input is missing before generating."
    else:
        inputs = ("This is a brand-new text-to-image generation with zero input images. "
                  "Do not request or reuse any conversation images. Omit both "
                  "num_last_images_to_include and referenced_image_paths from the tool call.")
    return (f"Use the built-in image generation tool once to create one {aspect_ratio} raster image. "
            f"{inputs} The tool saves this preview automatically. After generating, return the saved "
            "image path. If the tool fails, report its specific error.\n\nImage brief:\n" + brief)


def generate(contents, aspect_ratio):
    cli = executable()
    if not cli:
        raise RuntimeError("Không tìm thấy Codex CLI trong PATH của bàn dựng.")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    with tempfile.TemporaryDirectory(prefix="hoso-imagegen-") as temp:
        command = [cli, "exec", "--json", "--sandbox", "read-only", "--skip-git-repo-check",
                   "--ephemeral", "--ignore-user-config", "-c", "forced_login_method=chatgpt", "--enable", "image_generation",
                   "--disable", "shell_tool", "--disable", "apps", "--disable", "hooks"]
        for i, reference in enumerate(contents[:-1], 1):
            filename = f"ref-{i}.png"
            reference.save(Path(temp) / filename, "PNG")
            command += ["--image", filename]
        command.append("-")
        prompt = generation_prompt(contents[-1], aspect_ratio, len(contents) - 1)
        # The prompt travels over stdin. Only fixed flags and our own reference
        # filenames go through the Windows npm command shim.
        with subprocess.Popen(command, cwd=temp, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8", errors="replace") as process:
            try:
                output, stderr = process.communicate(prompt, timeout=600)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
                process.kill()
                process.communicate()
                raise RuntimeError("Codex ImageGen quá thời gian chờ 10 phút.") from None
        events = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
        if process.returncode or any(e.get("type") == "turn.failed" for e in events):
            raise RuntimeError(f"Codex ImageGen gặp lỗi (CLI {process.returncode}). {diagnostic(events, stderr)}".strip())
        return generated_image(events, home, stderr)
