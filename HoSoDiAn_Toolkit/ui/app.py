"""Local review desk. Run from any directory with: python ui/app.py."""
import asyncio
import csv
import hashlib
import io
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from episode import EPISODE_ID, Episode
import shopaikey
import codex_imagegen
import z_image

STATIC = Path(__file__).resolve().parent / "static"
ASSET_DIRS = {"char": "assets/characters", "loc": "assets/locations",
              "view": "assets/views", "prop": "assets/props"}
SEARCH = ["out/images", *ASSET_DIRS.values()]
FX = ["lights", "mist", "smoke", "dust", "sway", "sway2", "drip", "ripple",
      "ripple3", "glint", "cold", "grain", "dim", "shake", "shake_cut"]
ID_RE = re.compile(r"[A-Za-z0-9_]+\Z")
IMAGE_PREFERENCES = "out/image_model_settings.json"
SHARED_FILES = {"config.json", IMAGE_PREFERENCES, "out/image_model_prices.json"}
UNAVAILABLE_MODEL_NOTICE = "ShopAIKey vừa báo model này không có kênh trong gói của key. Hãy chọn model khác trong danh sách của key."


def stamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


class PromptEdit(BaseModel):
    prompt: str = Field(min_length=1, max_length=100000)


class EffectEdit(BaseModel):
    duration: float = Field(gt=0, le=3600, allow_inf_nan=False)
    fx: list[str]


class ReviewEdit(BaseModel):
    status: Literal["approved", "redo", "unreviewed"]
    note: str = Field(default="", max_length=2000)


class GeneratePreview(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    include_dependents: bool = False
    z_image_base_only: bool = False
    model: str | None = Field(default=None, max_length=128)


class ModelPrice(BaseModel):
    unit_price: float | None = Field(ge=0, le=1000, allow_inf_nan=False)


class DefaultImageModel(BaseModel):
    model: str = Field(min_length=1, max_length=128)


class GenerateConfirm(BaseModel):
    token: str


class RenderRequest(BaseModel):
    kind: Literal["clip", "roughcut", "dry-run"]
    scene: str | None = None


class RestoreRequest(BaseModel):
    filename: str


class EpisodeCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)


class SceneCreate(BaseModel):
    mode: Literal["image", "reuse", "card"] = "image"
    type: Literal["NỀN", "HĐ", "TƯ THẾ", "LD", "CẬN"] = "NỀN"
    duration: float = Field(gt=0, le=3600, allow_inf_nan=False)
    prompt: str = Field(default="", max_length=100000)
    end_prompt: str = Field(default="", max_length=100000)
    base: str | None = None
    chars: list[str] = Field(default_factory=list, max_length=20)
    title: str = Field(default="", max_length=120)
    text: str = Field(default="", max_length=2000)


class Desk:
    def __init__(self, root, episode_id="ep01", lock=None):
        self.root = Path(root).resolve()
        self.episode = Episode(self.root, episode_id)
        self.lock = lock if lock is not None else threading.RLock()
        self.pending = queue.Queue()
        self.tasks = []
        self.events = deque(maxlen=2000)
        self.event_id = 0
        self.plans = {}
        self.stopping = threading.Event()
        self.process = None
        self.worker = None
        self.model_cache = None
        self.model_lock = threading.Lock()
        self.model_rechecks = {}

    def path(self, relative):
        home = self.episode.home
        if relative == "jobs_ep01.json":
            path = self.episode.jobs
        elif relative == "effects_ep01.json":
            path = self.episode.effects
        elif relative in SHARED_FILES or relative.startswith("assets/"):
            home = self.root
            path = home / relative
        else:
            path = home / relative
        path = path.resolve()
        if not path.is_relative_to(home) or not path.is_relative_to(self.root):
            raise HTTPException(400, "Đường dẫn không hợp lệ.")
        return path

    def media_url(self, path, file):
        suffix = f"&episode={self.episode.id}" if self.episode.id != "ep01" else ""
        return f"/api/{path}?v={file.stat().st_mtime_ns}{suffix}"

    def read(self, name, fallback=None):
        p = self.path(name)
        if not p.exists() and fallback is not None:
            return fallback
        return json.loads(p.read_text(encoding="utf-8"))

    def write(self, name, value, backup=True):
        p = self.path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        indent = 2
        if p.exists():
            match = re.search(r'\n([ \t]+)"', p.read_text(encoding="utf-8"))
            if match:
                indent = match.group(1)
        if backup and p.exists():
            shutil.copy2(p, p.with_name(f"{p.stem}.backup-{stamp()}{p.suffix}"))
        fd, temporary = tempfile.mkstemp(prefix=".write-", suffix=".json", dir=p.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(value, f, ensure_ascii=False, indent=indent)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, p)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def jobs(self):
        data = self.read("jobs_ep01.json")
        if self.episode.id != "ep01":
            shared = json.loads((self.root / "jobs_ep01.json").read_text(encoding="utf-8"))
            data["assets"] = shared["assets"] + data["assets"]
        return {j["id"]: j for j in data["assets"] + data["scenes"]}

    def effects(self):
        return self.read("effects_ep01.json")["scenes"]

    def image_path(self, image_id):
        if not ID_RE.fullmatch(image_id):
            raise HTTPException(400, "Mã ảnh không hợp lệ.")
        return next((self.path(f"{d}/{image_id}.png") for d in SEARCH
                     if self.path(f"{d}/{image_id}.png").is_file()), None)

    def require_id(self, image_id):
        if image_id not in self.jobs() and not self.image_path(image_id):
            raise HTTPException(404, "Không tìm thấy ảnh hoặc công việc.")

    def output_path(self, job):
        folder = "out/images" if job["kind"] == "scene" else ASSET_DIRS[job["kind"]]
        return self.path(f"{folder}/{job['id']}.png")

    def image_info(self, image_id, statuses=None):
        path = self.image_path(image_id)
        statuses = statuses if statuses is not None else self.read("out/review_status.json", {})
        review = statuses.get(image_id, {})
        return {"id": image_id, "exists": bool(path), "url": self.image_url(image_id, path),
                "status": review.get("status", "unreviewed"), "note": review.get("note", "")}

    def image_url(self, image_id, path):
        return self.media_url(f"images/{image_id}/file", path) if path else None

    def clip_url(self, scene):
        p = self.path(f"out/clips/{scene}.mp4")
        return self.media_url(f"clips/{scene}", p) if p.is_file() else None

    @staticmethod
    def refs(job):
        return list(dict.fromkeys(([job["base"]] if job.get("base") else [])
                                 + job.get("refs", []) + [f"CHAR_{c}" for c in job.get("chars", [])]))

    @staticmethod
    def scene_images(scene, jobs):
        return list(dict.fromkeys([pair[0] for pair in scene.get("seq", [])]
                                 + [i for i in jobs if i == scene["scene"] or i.startswith(scene["scene"] + "_")]))

    def locations(self, ids, jobs, seen=None):
        seen = set() if seen is None else seen
        result = set()
        for i in ids:
            if i in seen:
                continue
            seen.add(i)
            if i.startswith("LOC_"):
                result.add(i)
            if i in jobs:
                result.update(self.locations(self.refs(jobs[i]), jobs, seen))
        return sorted(result)

    def dependents(self, ids, jobs):
        found = set(ids)
        while True:
            added = {i for i, job in jobs.items() if set(self.refs(job)) & found} - found
            if not added:
                return found - set(ids)
            found |= added

    def catalog(self):
        jobs = self.jobs()
        statuses = self.read("out/review_status.json", {})
        scenes = []
        for e in self.effects():
            ids = self.scene_images(e, jobs)
            images = [self.image_info(i, statuses) for i in ids]
            is_ui = bool(e.get("ui"))
            review = statuses.get(e["scene"], {}) if is_ui else {}
            status = review.get("status", "unreviewed")
            if images:
                status = ("redo" if any(i["status"] == "redo" for i in images) else
                          "approved" if all(i["status"] == "approved" for i in images) else "unreviewed")
            scenes.append({**e, "id": e["scene"], "images": images,
                           "status": status, "note": review.get("note", ""),
                           "ready": is_ui or bool(images) and all(i["exists"] for i in images),
                           "url": next((i["url"] for i in images if i["url"]), None),
                           "clip": self.clip_url(e["scene"]), "bases": self.locations(ids, jobs)})
        assets = {}
        for i, j in jobs.items():
            if j["kind"] != "scene":
                assets[i] = {**self.image_info(i, statuses), "kind": j["kind"], "editable": True}
        for kind, directory in ASSET_DIRS.items():
            for p in self.path(directory).glob("*.png"):
                if ID_RE.fullmatch(p.stem) and p.stem not in assets:
                    assets[p.stem] = {**self.image_info(p.stem, statuses), "kind": kind, "editable": False}
        return {"scenes": scenes, "assets": list(assets.values()), "fx": FX}

    def details(self, image_id):
        self.require_id(image_id)
        jobs = self.jobs()
        job = jobs.get(image_id)
        dependent_ids = self.dependents([image_id], jobs)
        used_by = [s["scene"] for s in self.effects()
                   if set(self.scene_images(s, jobs)) & (dependent_ids | {image_id})]
        history = []
        for p in sorted(self.path("out/images/_history").glob(f"{image_id}_*.png"), reverse=True):
            if re.fullmatch(re.escape(image_id) + r"_\d{8}-\d{6}(?:-\d+)?\.png", p.name):
                history.append({"filename": p.name, "url": self.media_url(f"images/{image_id}/history/{p.name}", p)})
        return {**self.image_info(image_id), "job": job,
                "references": [self.image_info(i) for i in self.refs(job)] if job else [],
                "dependents": sorted(dependent_ids), "used_by": used_by, "history": history}

    def backup_image(self, image_id, source=None):
        source = source or self.image_path(image_id)
        if source and source.exists():
            target = self.path(f"out/images/_history/{image_id}_{stamp()}.png")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            return target

    def fingerprint(self):
        h = hashlib.sha256()
        for name in ["config.json", "jobs_ep01.json"]:
            h.update(self.path(name).read_bytes())
        if self.episode.id != "ep01":
            h.update((self.root / "jobs_ep01.json").read_bytes())
        return h.hexdigest()

    def refresh_models(self, force=False):
        cfg = self.read("config.json")
        provider, _ = shopaikey.default_model(cfg)
        if provider not in (z_image.PROVIDER, codex_imagegen.PROVIDER) and not provider.startswith("shopaikey_"):
            return
        key = shopaikey.credential(self.root, cfg)
        key_hash = hashlib.sha256((key or "").encode()).digest()
        with self.model_lock:
            if (not force and self.model_cache and self.model_cache[0] == key_hash
                    and time.monotonic() - self.model_cache[1] < 300):
                return
            started = int(time.time())
            data = shopaikey.discover(key)
            with self.lock:
                self.model_cache = (key_hash, time.monotonic(), data)
                if force:
                    for model in data["available"]:
                        self.model_rechecks[key_hash, model] = started

    def recently_unavailable_models(self, cfg, key_hash):
        log = self.path("out/gen_log.csv")
        if not log.is_file():
            return set()
        cutoff = time.time() - 3600
        local_key = self.path(".env.local")
        env_name = cfg.get("shopaikey", {}).get("key_env", "SHOPAIKEY_API_KEY")
        if local_key.is_file() and not os.environ.get(env_name):
            cutoff = max(cutoff, int(local_key.stat().st_mtime))
        unavailable = set()
        with log.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("status") != "error":
                    continue
                model = shopaikey.unavailable_model(row.get("detail") or "")
                if not model:
                    continue
                try:
                    failed_at = datetime.fromisoformat(row["time"]).timestamp()
                except (KeyError, TypeError, ValueError):
                    continue
                if failed_at >= cutoff and failed_at >= self.model_rechecks.get((key_hash, model), 0):
                    unavailable.add(model)
        return unavailable

    def models(self):
        cfg = self.read("config.json")
        provider, default = shopaikey.default_model(cfg)
        local_default = provider == z_image.PROVIDER
        codex_default = provider == codex_imagegen.PROVIDER
        if local_default or codex_default:
            provider, default = shopaikey.default_model({**cfg, "provider": "shopaikey_native"})
        is_shop = provider.startswith("shopaikey_")
        key = shopaikey.credential(self.root, cfg) if is_shop else None
        key_hash = hashlib.sha256((key or "").encode()).digest()
        remote = self.model_cache[2] if is_shop and self.model_cache and self.model_cache[0] == key_hash else {}
        available = remote.get("available", set())
        unavailable = self.recently_unavailable_models(cfg, key_hash) if is_shop else set()
        public_prices = remote.get("prices", {})
        overrides = self.read("out/image_model_prices.json", {}) if is_shop else {}
        preferred = self.read(IMAGE_PREFERENCES, {}).get("model")
        ids = {default} if default else set()
        if is_shop:
            ids.update(shopaikey.NANO_LIMITS)
            ids.update({"gpt-image-2.5", *shopaikey.PUBLISHED_PRICES, *available, *public_prices, *overrides})
            ids.update(remote.get("discovered", []))
            if preferred:
                ids.add(preferred)
        models = []
        for model in ids - {z_image.MODEL, codex_imagegen.MODEL}:
            route = shopaikey.model_route(model) if is_shop else None
            if not route and model != default:
                continue
            model_provider, limit = route or (provider, None)
            # Preserve the CLI route for the active configured default.
            if model == default:
                model_provider = provider
            amount = shopaikey.price_number(overrides.get(model))
            source = "manual"
            if amount is None:
                amount, source = public_prices.get(model), "public"
            if amount is None:
                amount, source = shopaikey.PUBLISHED_PRICES.get(model) if is_shop else None, "snapshot"
            if amount is None and model == default:
                amount, source = shopaikey.price_number(cfg.get("price_per_image_usd")), "config"
            models.append({"id": model, "provider": model_provider, "max_references": limit,
                           "unit_price": amount, "price_source": source if amount is not None else None,
                           "price_group": shopaikey.PUBLISHED_PRICE_GROUPS.get(model) if source == "snapshot" else None,
                           "verified": model in available, "unavailable": model in unavailable})
        models.sort(key=lambda m: (m["unavailable"], not m["verified"], m["unit_price"] is None,
                                   m["unit_price"] or 0, m["id"]))
        cli_missing = not codex_imagegen.executable()
        models.append({"id": codex_imagegen.MODEL, "provider": codex_imagegen.PROVIDER, "max_references": None,
                       "unit_price": 0, "price_source": "codex", "price_group": None,
                       "verified": False, "unavailable": cli_missing,
                       "setup_error": "Cần cài Codex CLI và chạy codex login trên máy mở bàn dựng." if cli_missing else None})
        if codex_default:
            default = codex_imagegen.MODEL
        if z_image.enabled(cfg):
            problem = z_image.setup_error(cfg)
            models.append({"id": z_image.MODEL, "provider": z_image.PROVIDER, "max_references": 1,
                           "unit_price": 0, "price_source": "local", "price_group": None,
                           "verified": False, "unavailable": bool(problem), "setup_error": problem})
            if local_default:
                default = z_image.MODEL
        default = preferred if any(m["id"] == preferred for m in models) else default
        return {"models": models, "default": default, "shopaikey": is_shop,
                "key_configured": bool(key) if is_shop else None,
                "connection_checks": remote.get("checks", {}),
                "notice": remote.get("notice"), "price_url": shopaikey.PRICE_PAGE if is_shop else None}

    def get_model(self, model_id):
        catalog = self.models()
        model = next((m for m in catalog["models"] if m["id"] == (model_id or catalog["default"])), None)
        if not model:
            raise HTTPException(400, "Model tạo ảnh không được hỗ trợ.")
        return model

    def plan(self, body):
        jobs = self.jobs()
        if any(i not in jobs for i in body.ids):
            raise HTTPException(400, "Một số ảnh không có công việc tạo ảnh. Chọn ảnh có prompt.")
        requested = set(body.ids)
        # Match the existing CLI's --ids behavior, including implicit scene variants.
        def expand(ids):
            return {i for i in jobs if i in ids or i.split("_")[0] in ids}
        selected = expand(requested)
        dependencies = self.dependents(selected, jobs)
        if body.include_dependents:
            while True:
                expanded = expand(selected | self.dependents(selected, jobs))
                if expanded == selected:
                    break
                selected = expanded
        ordered, visiting, visited = [], set(), set()

        def visit(i):
            if i in visiting:
                raise HTTPException(400, "Phụ thuộc ảnh tạo thành vòng lặp.")
            if i in visited:
                return
            visiting.add(i)
            for dependency in self.refs(jobs[i]):
                if dependency in selected:
                    visit(dependency)
            visiting.remove(i)
            visited.add(i)
            ordered.append(i)

        for i in jobs:
            if i in selected:
                visit(i)
        model = self.get_model(body.model)
        local = model["provider"] == z_image.PROVIDER
        missing = sorted({d for i in ordered for d in self.refs(jobs[i])
                          if (not local or d == jobs[i].get("base")) and d not in selected and not self.image_path(d)})
        omitted = {i: refs for i in ordered if (refs := z_image.extra_refs(jobs[i]))} if local else {}
        price = model["unit_price"]
        limit = model["max_references"]
        excess = []
        if limit is not None and not local:
            for i in ordered:
                job = jobs[i]
                # Match build_contents, which sends base, refs, and sheets in order.
                count = bool(job.get("base")) + len(job.get("refs", [])) + len(job.get("chars", []))
                if count > limit:
                    excess.append({"id": i, "count": count})
        token = uuid.uuid4().hex
        public = {"token": token, "ids": ordered, "count": len(ordered),
                  "cost": round(len(ordered) * price, 6) if price is not None else None,
                  "unit_price": price, "model": model["id"], "provider": model["provider"],
                  "model_unavailable": (model.get("setup_error") or UNAVAILABLE_MODEL_NOTICE) if model["unavailable"] else None,
                  "omitted_references": omitted, "z_image_base_only": local and body.z_image_base_only,
                  "price_source": model["price_source"], "price_group": model["price_group"],
                  "max_references": limit, "too_many_refs": excess,
                  "dependents": sorted(dependencies), "implicit": sorted(expand(requested) - requested),
                  "missing": missing}
        self.plans = {k: v for k, v in self.plans.items() if v["expires"] > time.time()}
        self.plans[token] = {**public, "jobs": [jobs[i] for i in ordered],
                             "roles": self.read("jobs_ep01.json").get("roles", {}),
                             "fingerprint": self.fingerprint(), "expires": time.time() + 600}
        return public

    def redact(self, text):
        cfg = self.read("config.json")
        key_env = cfg.get("shopaikey", {}).get("key_env", "SHOPAIKEY_API_KEY")
        key = shopaikey.credential(self.root, cfg)
        if key:
            text = text.replace(key, "[ĐÃ ẨN]")
        for name, value in os.environ.items():
            if value and (name == key_env or any(w in name.upper() for w in ("KEY", "TOKEN", "SECRET", "PASSWORD"))):
                text = text.replace(value, "[ĐÃ ẨN]")
        text = re.sub(r"(?:sk-[\w-]{8,}|AIza[\w-]{20,})", "[ĐÃ ẨN]", text)
        text = re.sub(r"(?i)(bearer\s+|[?&]key=)[^\s&\"']+", r"\1[ĐÃ ẨN]", text)
        return text

    def emit(self, kind, **data):
        with self.lock:
            self.event_id += 1
            self.events.append({"id": self.event_id, "event": kind, "data": data})

    def enqueue(self, kind, scene=None, plan=None):
        task = {"id": uuid.uuid4().hex, "kind": kind, "scene": scene,
                "label": {"generate": "Tạo ảnh", "clip": "Dựng clip", "roughcut": "Dựng bản nháp", "dry-run": "Kiểm tra thử"}[kind],
                "status": "pending", "created": datetime.now().isoformat(timespec="seconds"),
                "images": plan["ids"] if plan else [], "model": plan["model"] if plan else None}
        self.tasks.append(task)
        self.pending.put((task, plan))
        self.emit("queue", task=dict(task))
        return dict(task)

    def busy_image(self, image_id):
        return any(t["status"] in ("pending", "running") and image_id in t["images"] for t in self.tasks)

    def start(self):
        self.worker = threading.Thread(target=self.run, daemon=True, name="video-desk-queue")
        self.worker.start()

    def stop(self):
        self.stopping.set()
        with self.lock:
            p = self.process
            if p and p.poll() is None:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
                else:
                    try:
                        os.killpg(p.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
            self.pending.put(None)
        if self.worker:
            self.worker.join(timeout=5)

    def run(self):
        while not self.stopping.is_set():
            item = self.pending.get()
            if item is None:
                self.pending.task_done()
                break
            task, plan = item
            temporary = None
            before = {}
            try:
                with self.lock:
                    if self.stopping.is_set():
                        break
                    task["status"] = "running"
                    self.emit("queue", task=dict(task))
                    command = [sys.executable, "-u"]
                    if plan:
                        if plan["fingerprint"] != self.fingerprint():
                            raise RuntimeError("Prompt hoặc cấu hình đã thay đổi. Vui lòng xác nhận lại chi phí.")
                        model = self.get_model(plan["model"])
                        if model["unavailable"]:
                            raise RuntimeError(model.get("setup_error") or UNAVAILABLE_MODEL_NOTICE)
                        # A snapshot preserves the exact confirmed set and dependency order.
                        fd, temporary = tempfile.mkstemp(prefix="ui-jobs-", suffix=".json", dir=self.root)
                        with os.fdopen(fd, "w", encoding="utf-8") as f:
                            json.dump({"roles": plan["roles"], "assets": [], "scenes": plan["jobs"]}, f, ensure_ascii=False)
                        for job in plan["jobs"]:
                            p = self.output_path(job)
                            self.backup_image(job["id"], p)
                            before[job["id"]] = p.stat().st_mtime_ns if p.exists() else None
                        command += ["gen_images.py", "--force", "--ids", ",".join(plan["ids"]), "--jobs", temporary,
                                    "--model", plan["model"], "--provider", plan["provider"],
                                    "--price-per-image", str(plan["unit_price"])]
                        if plan["z_image_base_only"]:
                            command.append("--z-image-base-only")
                    elif task["kind"] == "dry-run":
                        command += ["gen_images.py", "--dry-run"]
                    elif task["kind"] == "clip":
                        command += ["make_video.py", "--scenes", task["scene"]]
                    else:
                        command += ["make_video.py", "--roughcut"]
                    if self.episode.id != "ep01":
                        command += ["--episode", self.episode.id]
                    self.emit("log", task_id=task["id"], text=f"Bắt đầu: {task['label']} {task['scene'] or ''}")
                    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
                    self.process = subprocess.Popen(command, cwd=self.root, env=env, stdout=subprocess.PIPE,
                                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                                                    start_new_session=os.name != "nt")
                    process = self.process
                reported_error = False
                for line in process.stdout:
                    line = self.redact(line.rstrip())
                    if "[LỖI]" in line or "[BỎ QUA]" in line or "Cảnh báo:" in line:
                        reported_error = True
                    self.emit("log", task_id=task["id"], text=line)
                code = process.wait()
                process.stdout.close()
                with self.lock:
                    # The original CLIs can exit 0 after skipping jobs; reflect this in the UI.
                    if plan:
                        statuses = self.read("out/review_status.json", {})
                        for job in plan["jobs"]:
                            p = self.output_path(job)
                            changed = p.exists() and p.stat().st_mtime_ns != before[job["id"]]
                            if changed:
                                statuses[job["id"]] = {**statuses.get(job["id"], {}), "status": "unreviewed"}
                            else:
                                reported_error = True
                        self.write("out/review_status.json", statuses, backup=False)
                    task["status"] = "failed" if code or reported_error else "done"
                    task["exit_code"] = code
            except Exception as exc:
                with self.lock:
                    task["status"] = "failed"
                self.emit("log", task_id=task["id"], text=self.redact(str(exc)))
            finally:
                if temporary and os.path.exists(temporary):
                    os.unlink(temporary)
                with self.lock:
                    self.process = None
                    self.emit("queue", task=dict(task))
                    self.emit("refresh")
                self.pending.task_done()

    def overview(self):
        catalog = self.catalog()
        all_images = {i["id"]: i for s in catalog["scenes"] for i in s["images"]}
        all_images.update({i["id"]: i for i in catalog["assets"]})
        cfg = self.read("config.json")
        image_models = self.models()
        model = image_models["default"]
        selection = next((m for m in image_models["models"] if m["id"] == model), {})
        rows = []
        log = self.path("out/gen_log.csv")
        if log.exists():
            with log.open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
        ok = sum(r.get("status") == "ok" for r in rows)
        errors = sum(r.get("status") == "error" for r in rows)
        fallback_price = cfg.get("price_per_image_usd", 0)
        total_cost = 0
        for row in rows:
            if row.get("status") != "ok":
                continue
            try:
                detail = json.loads(row.get("detail") or "null")
            except ValueError:
                detail = None
            unit_price = shopaikey.price_number(detail.get("unit_price")) if isinstance(detail, dict) else None
            total_cost += fallback_price if unit_price is None else unit_price
        roughcut = self.path(f"out/{self.episode.draft.name}")
        narration = self.episode.narration(cfg)
        return {"total_images": len(all_images), "existing_images": sum(i["exists"] for i in all_images.values()),
                "approved": sum(s["status"] == "approved" for s in catalog["scenes"]),
                "redo": sum(s["status"] == "redo" for s in catalog["scenes"]),
                "clips": sum(bool(s["clip"]) for s in catalog["scenes"]), "scene_count": len(catalog["scenes"]),
                "logged_generations": ok + errors, "successful_generations": ok, "errors": errors,
                "estimated_cost": round(total_cost, 6),
                "provider": selection.get("provider"), "model": model, "unit_price": selection.get("unit_price"),
                "roughcut": self.media_url("roughcut", roughcut) if roughcut.is_file() else None,
                "has_narration": narration.is_file()}


def create_app(root=ROOT):
    first = Desk(root)
    root = first.root
    episodes_dir = first.path("episodes")
    desks = {"ep01": first}
    running = False
    # Serve the HTML loaded with this process's API routes, even during edits.
    index_html = (STATIC / "index.html").read_bytes()

    def episode_desk(episode: str = "ep01"):
        if not EPISODE_ID.fullmatch(episode):
            raise HTTPException(404, "Không tìm thấy tập.")
        with first.lock:
            if episode not in desks:
                desk = Desk(root, episode, lock=first.lock)
                if not desk.path("episode.json").is_file():
                    raise HTTPException(404, "Không tìm thấy tập.")
                if running:
                    desk.start()
                desks[episode] = desk
            return desks[episode]

    def list_episodes():
        title = next((scene["ui"].get("sub", "").partition(": ")[2] for scene in first.effects()
                      if scene.get("ui", {}).get("style") == "title"), "") or "Cái giếng nuốt người"
        items = [{"id": "ep01", "title": title}]
        for home in episodes_dir.glob("ep*"):
            if home.name == "ep01" or not EPISODE_ID.fullmatch(home.name) or home.is_symlink():
                continue
            metadata = home / "episode.json"
            if metadata.is_file():
                items.append({"id": home.name, "title": json.loads(metadata.read_text(encoding="utf-8"))["title"]})
        return sorted(items, key=lambda item: int(item["id"][2:]))

    def asset_busy(desk, image_id, job):
        path = desk.image_path(image_id) if job is None else None
        shared = job["kind"] != "scene" if job else path and path.is_relative_to(root / "assets")
        if not shared:
            return desk.busy_image(image_id)
        return any(other.busy_image(image_id) for other in desks.values())

    @asynccontextmanager
    async def lifespan(app):
        nonlocal running
        running = True
        for desk in desks.values():
            desk.start()
        try:
            yield
        finally:
            with first.lock:
                running = False
                active_desks = list(desks.values())
            for desk in active_desks:
                desk.stop()

    app = FastAPI(title="Hồ Sơ Dị Án", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.desk = first
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def local_only(request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            content_type = request.headers.get("content-type", "").partition(";")[0].lower()
            audio_upload = (request.method == "PUT" and request.url.path == "/api/narration"
                            and content_type in {"audio/mpeg", "audio/mp3", "application/octet-stream"})
            if ((origin and urlparse(origin).netloc != request.headers.get("host"))
                    or request.headers.get("sec-fetch-site") == "cross-site"
                    or (content_type != "application/json" and not audio_upload)):
                return JSONResponse({"detail": "Chỉ chấp nhận yêu cầu từ giao diện cục bộ."}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse(index_html, headers={"Cache-Control": "no-store"})

    @app.get("/api/episodes")
    def episodes():
        with first.lock:
            return list_episodes()

    @app.post("/api/episodes", status_code=201)
    def add_episode(body: EpisodeCreate):
        title = body.title.strip()
        if not title:
            raise HTTPException(400, "Nhập tên tập.")
        with first.lock:
            episodes_dir.mkdir(exist_ok=True)
            taken = [int(path.name[2:]) for path in episodes_dir.glob("ep*")
                     if EPISODE_ID.fullmatch(path.name)]
            episode_id = f"ep{max([1, *taken]) + 1:02d}"
            episode = Episode(root, episode_id)
            parent = first.read("jobs_ep01.json")
            jobs = {"roles": parent.get("roles", {}), "assets": [], "scenes": []}
            effects = {"fps": first.read("effects_ep01.json").get("fps", 12), "scenes": []}
            with tempfile.TemporaryDirectory(prefix=".new-episode-", dir=episodes_dir) as temp:
                home = Path(temp) / episode_id
                home.mkdir()
                for name, data in (("episode.json", {"title": title}), ("jobs.json", jobs), ("effects.json", effects)):
                    (home / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                home.rename(episode.home)
            return {"id": episode_id, "title": title}

    @app.put("/api/narration")
    async def upload_narration(request: Request, desk: Desk = Depends(episode_desk)):
        if request.headers.get("content-type", "").partition(";")[0].lower() == "application/json":
            raise HTTPException(415, "Chọn tệp lời kể MP3.")
        target = desk.episode.narration(desk.read("config.json"))
        if not target.resolve().is_relative_to(desk.episode.home):
            raise HTTPException(400, "Đường dẫn lời kể phải nằm trong thư mục tập.")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".narration-", dir=target.parent) as temp:
            uploaded = Path(temp) / "narration.mp3"
            with uploaded.open("wb") as output:
                async for chunk in request.stream():
                    output.write(chunk)
            try:
                probe = await asyncio.create_subprocess_exec(
                    "ffprobe", "-v", "error", "-select_streams", "a:0",
                    "-show_entries", "stream=codec_name:format=duration", "-of", "json", str(uploaded),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                result, _ = await probe.communicate()
            except FileNotFoundError:
                raise HTTPException(503, "Cần FFmpeg (ffprobe) để kiểm tra tệp lời kể.") from None
            info = json.loads(result) if probe.returncode == 0 else {}
            stream = next(iter(info.get("streams", [])), {})
            duration = info.get("format", {}).get("duration")
            if stream.get("codec_name") != "mp3" or not duration or duration == "N/A":
                raise HTTPException(400, "Tệp lời kể phải là MP3 hợp lệ.")
            with desk.lock:
                if any(t["kind"] == "roughcut" and t["status"] in {"pending", "running"} for t in desk.tasks):
                    raise HTTPException(409, "Chờ bản nháp dựng xong trước khi thay lời kể.")
                uploaded.replace(target)
                desk.emit("refresh")
            return {"duration": float(duration)}

    @app.post("/api/scenes", status_code=201)
    def add_scene(body: SceneCreate, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            spec = desk.read("effects_ep01.json")
            jobs = desk.read("jobs_ep01.json")
            all_jobs = desk.jobs()
            used_ids = set(all_jobs) | {scene["scene"] for scene in spec["scenes"]}
            numbers = [int(match[1]) for name in used_ids if (match := re.fullmatch(r"S(\d+)(?:_.*)?", name))]
            number = max(numbers, default=0) + 1
            scene_id = f"S{number:02d}"
            while desk.image_path(scene_id) or desk.image_path(scene_id + "_end"):
                number += 1
                scene_id = f"S{number:02d}"
            scene = {"scene": scene_id, "type": body.type, "duration": body.duration, "fx": []}
            if body.mode == "card":
                if not body.title.strip():
                    raise HTTPException(400, "Nhập tiêu đề thẻ chữ.")
                scene.update(type="UI", ui={"style": "card", "title": body.title.strip(),
                                            "lines": [line.strip() for line in body.text.splitlines() if line.strip()]})
            else:
                if body.base and body.base not in all_jobs and not desk.image_path(body.base):
                    raise HTTPException(400, "Ảnh nền không có trong tập hoặc thư viện.")
                if body.mode == "reuse":
                    if not body.base:
                        raise HTTPException(400, "Chọn ảnh có sẵn cho cảnh.")
                    scene["seq"] = [[body.base, 1]]
                else:
                    if not body.prompt.strip():
                        raise HTTPException(400, "Nhập prompt cho cảnh.")
                    for char in body.chars:
                        ref = f"CHAR_{char}"
                        if ref not in all_jobs and not desk.image_path(ref):
                            raise HTTPException(400, "Không tìm thấy ảnh tham chiếu nhân vật.")
                    chars = list(dict.fromkeys(body.chars))
                    jobs["scenes"].append({"id": scene_id, "kind": "scene", "base": body.base,
                                           "refs": [], "chars": chars, "prompt": body.prompt.strip()})
                    scene["seq"] = [[scene_id, 1]]
                    if body.end_prompt.strip():
                        end_id = scene_id + "_end"
                        jobs["scenes"].append({"id": end_id, "kind": "scene", "base": scene_id,
                                               "refs": [], "chars": chars, "prompt": body.end_prompt.strip()})
                        scene["seq"] = [[scene_id, 0.5], [end_id, 0.5]]
                    desk.write("jobs_ep01.json", jobs)
            spec["scenes"].append(scene)
            desk.write("effects_ep01.json", spec)
            desk.emit("refresh")
            return {"id": scene_id}

    @app.get("/api/catalog")
    def catalog(desk: Desk = Depends(episode_desk)):
        with desk.lock:
            return desk.catalog()

    @app.get("/api/overview")
    def overview(desk: Desk = Depends(episode_desk)):
        with desk.lock:
            return desk.overview()

    @app.get("/api/image-models")
    def image_models(refresh: bool = False, cached_only: bool = False, desk: Desk = Depends(episode_desk)):
        if refresh or not cached_only:
            desk.refresh_models(force=refresh)
        with desk.lock:
            return desk.models()

    @app.put("/api/image-models/default")
    def set_default_image_model(body: DefaultImageModel, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            model = desk.get_model(body.model)
            if model["unavailable"]:
                raise HTTPException(409, model.get("setup_error") or UNAVAILABLE_MODEL_NOTICE)
            desk.write(IMAGE_PREFERENCES, {"model": body.model}, backup=False)
            return desk.models()

    @app.put("/api/image-models/{model_id}/price")
    def image_model_price(model_id: str, body: ModelPrice, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            if not desk.get_model(model_id)["provider"].startswith("shopaikey_"):
                raise HTTPException(400, "Chỉ áp dụng đơn giá riêng cho model ShopAIKey.")
            name = "out/image_model_prices.json"
            prices = desk.read(name, {})
            if body.unit_price is None:
                prices.pop(model_id, None)
            else:
                prices[model_id] = body.unit_price
            desk.write(name, prices, backup=False)
            return desk.models()

    @app.get("/api/images/{image_id}")
    def detail(image_id: str, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            return desk.details(image_id)

    @app.get("/api/images/{image_id}/file")
    def image_file(image_id: str, pixel: bool = False, desk: Desk = Depends(episode_desk)):
        path = desk.image_path(image_id)
        if not path:
            raise HTTPException(404, "Chưa có ảnh.")
        if pixel:
            with Image.open(path) as im:
                # Match make_video.load: RGB -> BOX downsample -> nearest-neighbor display.
                im = im.convert("RGB")
                if desk.read("config.json").get("remove_corner_logo"):
                    sys.path.insert(0, str(ROOT)) if str(ROOT) not in sys.path else None
                    from make_video import remove_logo
                    im = remove_logo(im)
                im = im.resize((320, 180), Image.Resampling.BOX)
                buf = io.BytesIO()
                im.save(buf, format="PNG")
            return Response(buf.getvalue(), media_type="image/png")
        return FileResponse(path)

    def history_path(desk, image_id, filename):
        desk.require_id(image_id)
        if not re.fullmatch(re.escape(image_id) + r"_\d{8}-\d{6}(?:-\d+)?\.png", filename):
            raise HTTPException(400, "Tên phiên bản không hợp lệ.")
        p = desk.path(f"out/images/_history/{filename}")
        if not p.is_file():
            raise HTTPException(404, "Không tìm thấy phiên bản.")
        return p

    @app.get("/api/images/{image_id}/history/{filename}")
    def history_file(image_id: str, filename: str, desk: Desk = Depends(episode_desk)):
        return FileResponse(history_path(desk, image_id, filename))

    @app.post("/api/images/{image_id}/restore")
    def restore(image_id: str, body: RestoreRequest, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            if asset_busy(desk, image_id, desk.jobs().get(image_id)):
                raise HTTPException(409, "Ảnh đang nằm trong hàng đợi. Chờ tác vụ kết thúc trước khi khôi phục.")
            source = history_path(desk, image_id, body.filename)
            target = desk.image_path(image_id)
            if target is None:
                target = desk.output_path(desk.jobs()[image_id])
            desk.backup_image(image_id, target)
            target.parent.mkdir(parents=True, exist_ok=True)
            # Copy then replace atomically; neither the history nor previous image is deleted.
            fd, temporary = tempfile.mkstemp(prefix=".restore-", dir=target.parent)
            os.close(fd)
            try:
                shutil.copyfile(source, temporary)
                os.replace(temporary, target)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            statuses = desk.read("out/review_status.json", {})
            statuses[image_id] = {**statuses.get(image_id, {}), "status": "unreviewed"}
            desk.write("out/review_status.json", statuses, backup=False)
            desk.emit("refresh")
            return desk.details(image_id)

    @app.put("/api/images/{image_id}/prompt")
    def save_prompt(image_id: str, body: PromptEdit, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            data = desk.read("jobs_ep01.json")
            job = next((j for j in data["assets"] + data["scenes"] if j["id"] == image_id), None)
            owner = desk
            if job is None and desk.episode.id != "ep01":
                data = first.read("jobs_ep01.json")
                job = next((j for j in data["assets"] if j["id"] == image_id), None)
                owner = first
            if job is None:
                path = desk.image_path(image_id)
                kind = next((k for k, directory in ASSET_DIRS.items()
                             if path and path.parent == desk.path(directory)), None)
                if not kind:
                    raise HTTPException(404, "Không tìm thấy tài sản để thêm prompt.")
                job = {"id": image_id, "kind": kind, "base": None, "refs": [], "chars": []}
                data["assets"].append(job)
            job["prompt"] = body.prompt
            owner.write("jobs_ep01.json", data)
            return {"saved": True}

    @app.put("/api/scenes/{scene_id}/effects")
    def save_effects(scene_id: str, body: EffectEdit, desk: Desk = Depends(episode_desk)):
        if any(fx not in FX for fx in body.fx):
            raise HTTPException(400, "Hiệu ứng không được hỗ trợ.")
        with desk.lock:
            data = desk.read("effects_ep01.json")
            scene = next((s for s in data["scenes"] if s["scene"] == scene_id), None)
            if scene is None:
                raise HTTPException(404, "Không tìm thấy cảnh.")
            scene.update(duration=body.duration, fx=list(dict.fromkeys(body.fx)))
            desk.write("effects_ep01.json", data)
            return {"saved": True}

    @app.put("/api/review/{image_id}")
    def save_review(image_id: str, body: ReviewEdit, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            if image_id not in {s["scene"] for s in desk.effects() if s.get("ui")}:
                desk.require_id(image_id)
                if body.status == "approved" and not desk.image_path(image_id):
                    raise HTTPException(400, "Chưa có ảnh để duyệt.")
            statuses = desk.read("out/review_status.json", {})
            statuses[image_id] = {**body.model_dump(), "updated": datetime.now().isoformat(timespec="seconds")}
            desk.write("out/review_status.json", statuses, backup=False)
            return statuses[image_id]

    @app.post("/api/generation/preview")
    def preview(body: GeneratePreview, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            return desk.plan(body)

    @app.post("/api/generation/confirm")
    def confirm(body: GenerateConfirm, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            plan = desk.plans.get(body.token)
            if not plan or plan["expires"] < time.time() or plan["fingerprint"] != desk.fingerprint():
                raise HTTPException(409, "Dự toán đã thay đổi hoặc hết hạn. Mở lại hộp xác nhận.")
            model = desk.get_model(plan["model"])
            if model["unavailable"]:
                raise HTTPException(409, model.get("setup_error") or UNAVAILABLE_MODEL_NOTICE)
            if plan["omitted_references"] and not plan["z_image_base_only"]:
                raise HTTPException(400, "Cần đồng ý chỉ dùng prompt và ảnh nền khi tạo bằng Z-Image.")
            if plan["missing"]:
                raise HTTPException(400, "Cần tạo các ảnh tham chiếu còn thiếu trước.")
            if plan["too_many_refs"]:
                raise HTTPException(400, "Model không hỗ trợ đủ số ảnh tham chiếu cho tác vụ này.")
            if model["unit_price"] != plan["unit_price"]:
                raise HTTPException(409, "Đơn giá đã thay đổi. Tính lại dự toán trước khi xếp hàng.")
            if plan["unit_price"] is None:
                raise HTTPException(400, "Cần đặt đơn giá cho model trước khi tạo ảnh.")
            if any(asset_busy(desk, job["id"], job) for job in plan["jobs"]):
                raise HTTPException(409, "Một số ảnh đã có trong hàng đợi.")
            del desk.plans[body.token]
            return desk.enqueue("generate", plan=plan)

    @app.post("/api/queue")
    def add_task(body: RenderRequest, desk: Desk = Depends(episode_desk)):
        with desk.lock:
            scenes = {e["scene"] for e in desk.effects()}
            if body.kind == "clip" and body.scene not in scenes:
                raise HTTPException(404, "Không tìm thấy cảnh.")
            if body.kind == "roughcut" and not scenes:
                raise HTTPException(400, "Thêm ít nhất một cảnh trước khi dựng bản nháp.")
            return desk.enqueue(body.kind, body.scene)

    @app.get("/api/queue")
    def tasks(desk: Desk = Depends(episode_desk)):
        with desk.lock:
            return [dict(t) for t in desk.tasks]

    @app.get("/api/events")
    async def events(request: Request, desk: Desk = Depends(episode_desk)):
        try:
            cursor = int(request.headers.get("last-event-id", "0"))
        except ValueError:
            cursor = 0
        if cursor > desk.event_id:
            cursor = 0

        async def stream():
            nonlocal cursor
            last_heartbeat = 0
            while not desk.stopping.is_set() and not await request.is_disconnected():
                with desk.lock:
                    batch = [e for e in desk.events if e["id"] > cursor]
                for event in batch:
                    cursor = event["id"]
                    yield f"id: {cursor}\nevent: {event['event']}\ndata: {json.dumps(event['data'], ensure_ascii=False)}\n\n"
                if time.monotonic() - last_heartbeat > 10:
                    yield ": kết nối đang hoạt động\n\n"
                    last_heartbeat = time.monotonic()
                await asyncio.sleep(0.25)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    @app.get("/api/clips/{scene_id}")
    def clip(scene_id: str, desk: Desk = Depends(episode_desk)):
        if scene_id not in {e["scene"] for e in desk.effects()}:
            raise HTTPException(404, "Không tìm thấy cảnh.")
        p = desk.path(f"out/clips/{scene_id}.mp4")
        if not p.is_file():
            raise HTTPException(404, "Chưa có clip.")
        return FileResponse(p, media_type="video/mp4")

    @app.get("/api/roughcut")
    def roughcut(desk: Desk = Depends(episode_desk)):
        p = desk.path(f"out/{desk.episode.draft.name}")
        if not p.is_file():
            raise HTTPException(404, "Chưa có bản nháp.")
        return FileResponse(p, media_type="video/mp4")

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=8800, access_log=False, timeout_graceful_shutdown=3,
    ))

    def open_browser():
        for _ in range(40):
            if server.started:
                webbrowser.open("http://localhost:8800")
                return
            time.sleep(0.25)

    if "--no-browser" not in sys.argv:
        threading.Thread(target=open_browser, daemon=True).start()
    server.run()
