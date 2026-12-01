"""Offline integration tests: temporary project copies, never paid API calls."""
import asyncio
import base64
import csv
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from fastapi.testclient import TestClient
from PIL import Image

APP_PATH = Path(__file__).resolve().parents[1] / "app.py"
spec = importlib.util.spec_from_file_location("desk_app", APP_PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
SOURCE = APP_PATH.parents[1]


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="hoso-ui-test-")
        self.root = Path(self.tmp.name)
        for name in ["config.json", "jobs_ep01.json", "effects_ep01.json", "gen_images.py",
                     "make_video.py", "shopaikey.py", "episode.py", "z_image.py", "codex_imagegen.py"]:
            shutil.copy2(SOURCE / name, self.root / name)
        self.app = module.create_app(self.root)
        self.desk = self.app.state.desk
        # Keep cloud regression fixtures independent of the operator's default model and price.
        cfg = self.desk.read("config.json")
        cfg.update(provider="shopaikey_native", price_per_image_usd=0.067)
        cfg["shopaikey"].update(native_model="gemini-3.1-flash-image", key_env="SHOPAIKEY_API_KEY")
        self.desk.write("config.json", cfg, backup=False)
        self.client = TestClient(self.app, base_url="http://127.0.0.1")
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.tmp.cleanup()

    def image(self, image_id, color="red", directory="out/images"):
        p = self.root / directory / f"{image_id}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (640, 360), color).save(p)
        return p

    def wait_task(self, task_id, episode="ep01"):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            tasks = self.client.get("/api/queue", params={"episode": episode}).json()
            task = next(t for t in tasks if t["id"] == task_id)
            if task["status"] in ("done", "failed"):
                return task
            time.sleep(0.04)
        self.fail("Queue timed out")

    def test_catalog_includes_all_scenes_reused_assets_and_imports(self):
        self.image("CHAR_KHANG", directory="assets/characters")
        self.image("VIEW_WELL_TOP", directory="assets/views")
        result = self.client.get("/api/catalog")
        self.assertEqual(result.status_code, 200)
        data = result.json()
        self.assertEqual(len(data["scenes"]), 66)
        scene = next(s for s in data["scenes"] if s["id"] == "S04")
        self.assertEqual(scene["images"][0]["id"], "VIEW_WELL_TOP")
        self.assertTrue(scene["ready"])
        self.assertTrue(any(a["id"] == "CHAR_KHANG" for a in data["assets"]))
        self.assertTrue(next(s for s in data["scenes"] if s["id"] == "S05")["ready"])
        self.assertIn("LOC_01A_SANG", next(s for s in data["scenes"] if s["id"] == "S10")["bases"])
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_server_keeps_its_html_until_restarted(self):
        static = self.root / "static"
        static.mkdir()
        index = static / "index.html"
        index.write_text("<p>Version A</p>")
        with patch.object(module, "STATIC", static):
            first = module.create_app(self.root)
            index.write_text("<p>Version B</p>")
            second = module.create_app(self.root)
        for app, expected in [(first, "Version A"), (second, "Version B")]:
            with TestClient(app, base_url="http://127.0.0.1") as client:
                page = client.get("/")
                self.assertIn(expected, page.text)
                self.assertEqual(page.headers["cache-control"], "no-store")

    def test_prompt_backup_is_byte_identical_and_preserves_other_jobs(self):
        path = self.root / "jobs_ep01.json"
        original = path.read_bytes()
        response = self.client.put("/api/images/S01/prompt", json={"prompt": "Đêm bên giếng"})
        self.assertEqual(response.status_code, 200)
        backups = list(self.root.glob("jobs_ep01.backup-*.json"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        before = json.loads(original)
        after = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(path.read_text(encoding="utf-8").splitlines()[1], original.decode().splitlines()[1])
        self.assertEqual(after["assets"], before["assets"])
        self.assertEqual(after["scenes"][1:], before["scenes"][1:])
        self.assertEqual(after["scenes"][0]["prompt"], "Đêm bên giếng")
        self.client.put("/api/images/S01/prompt", json={"prompt": "Một thay đổi khác"})
        self.assertEqual(len(list(self.root.glob("jobs_ep01.backup-*.json"))), 2)

    def test_imported_asset_can_get_prompt_and_dependencies(self):
        self.image("CHAR_KHANG", directory="assets/characters")
        detail = self.client.get("/api/images/CHAR_KHANG").json()
        self.assertIsNone(detail["job"])
        self.assertTrue(detail["used_by"])
        response = self.client.put("/api/images/CHAR_KHANG/prompt", json={"prompt": "Bảng nhân vật Khang"})
        self.assertEqual(response.status_code, 200)
        job = self.desk.jobs()["CHAR_KHANG"]
        self.assertEqual(job["kind"], "char")
        self.assertEqual(self.desk.output_path(job).parent, self.root / "assets/characters")

    def test_effects_validation_and_backup(self):
        p = self.root / "effects_ep01.json"
        original = p.read_bytes()
        before = json.loads(original)["scenes"][0]
        self.assertEqual(self.client.put("/api/scenes/S01/effects", json={"duration": -1, "fx": []}).status_code, 422)
        self.assertEqual(self.client.put("/api/scenes/S01/effects", json={"duration": 2, "fx": ["invalid"]}).status_code, 400)
        self.assertEqual(self.client.put("/api/scenes/S01/effects", json={"duration": 2.5, "fx": ["mist"]}).status_code, 200)
        self.assertEqual(next(self.root.glob("effects_ep01.backup-*.json")).read_bytes(), original)
        after = json.loads(p.read_text(encoding="utf-8"))["scenes"][0]
        self.assertEqual(after["seq"], before["seq"])
        self.assertEqual(after["duration"], 2.5)

    def test_review_persistence_and_missing_approval(self):
        self.assertEqual(self.client.put("/api/review/S01", json={"status": "approved"}).status_code, 400)
        self.image("S01")
        self.assertEqual(self.client.put("/api/review/S01", json={"status": "approved", "note": "Đẹp"}).status_code, 200)
        self.assertEqual(self.desk.read("out/review_status.json")["S01"]["note"], "Đẹp")
        self.client.put("/api/review/S05", json={"status": "redo", "note": "Đổi chữ"})
        ui_scene = next(s for s in self.client.get("/api/catalog").json()["scenes"] if s["id"] == "S05")
        self.assertEqual(ui_scene["note"], "Đổi chữ")

    def test_restore_preserves_both_versions_and_pixel_dimensions(self):
        p = self.image("S01")
        old = p.read_bytes()
        history = self.desk.backup_image("S01")
        self.image("S01", "blue")
        current = p.read_bytes()
        response = self.client.post("/api/images/S01/restore", json={"filename": history.name})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(p.read_bytes(), old)
        versions = list((self.root / "out/images/_history").glob("*.png"))
        self.assertEqual(len(versions), 2)
        self.assertTrue(any(v.read_bytes() == current for v in versions))
        self.assertEqual(history.read_bytes(), old)
        pixel = self.client.get("/api/images/S01/file?pixel=true")
        self.assertEqual(Image.open(io.BytesIO(pixel.content)).size, (320, 180))
        self.assertIn("?v=", response.json()["url"])
        bad = self.client.post("/api/images/S01/restore", json={"filename": "../../config.json"})
        self.assertEqual(bad.status_code, 400)

    def test_plan_matches_cli_variants_and_orders_transitive_dependencies(self):
        model = "nano-banana-2"
        self.client.put(f"/api/image-models/{model}/price", json={"unit_price": .067}).raise_for_status()
        plan = self.client.post("/api/generation/preview", json={"ids": ["S02"], "model": model}).json()
        self.assertEqual(plan["ids"], ["S02", "S02_end"])
        self.assertEqual(plan["count"], 2)
        self.assertAlmostEqual(plan["cost"], .134)
        self.assertEqual(plan["implicit"], ["S02_end"])
        self.assertIn("LOC_05B", plan["missing"])
        self.assertEqual(self.client.post("/api/generation/confirm", json={"token": plan["token"]}).status_code, 400)
        plan = self.client.post("/api/generation/preview", json={"ids": ["S09"], "include_dependents": True}).json()
        self.assertIn("S10", plan["ids"])
        self.assertLess(plan["ids"].index("S09"), plan["ids"].index("S10"))

    def test_stale_plan_rejected_without_subprocess(self):
        plan = self.client.post("/api/generation/preview", json={"ids": ["S65"]}).json()
        self.client.put("/api/images/S65/prompt", json={"prompt": "Thay đổi"})
        self.assertEqual(self.client.post("/api/generation/confirm", json={"token": plan["token"]}).status_code, 409)
        self.assertEqual(self.client.get("/api/queue").json(), [])

    def test_real_dry_run_serial_queue_and_events(self):
        first = self.client.post("/api/queue", json={"kind": "dry-run"}).json()
        second = self.client.post("/api/queue", json={"kind": "dry-run"}).json()
        self.assertEqual(self.wait_task(first["id"])["status"], "done")
        self.assertEqual(self.wait_task(second["id"])["status"], "done")
        events = list(self.desk.events)
        finished = next(e["id"] for e in events if e["event"] == "queue" and e["data"]["task"]["id"] == first["id"] and e["data"]["task"]["status"] == "done")
        started = next(e["id"] for e in events if e["event"] == "queue" and e["data"]["task"]["id"] == second["id"] and e["data"]["task"]["status"] == "running")
        self.assertLess(finished, started)
        self.assertTrue(any("Ước tính" in e["data"].get("text", "") for e in events))
        self.assertFalse((self.root / "out/gen_log.csv").exists())

    def test_generation_archives_every_implicit_image_and_resets_review(self):
        # Replace the script ONLY in the disposable fixture with an offline generator.
        (self.root / "gen_images.py").write_text('''import argparse, json, pathlib, os
from PIL import Image
p=argparse.ArgumentParser(); p.add_argument('--force',action='store_true'); p.add_argument('--ids'); p.add_argument('--jobs')
p.add_argument('--model'); p.add_argument('--provider'); p.add_argument('--price-per-image'); a=p.parse_args()
assert (a.model, a.provider, a.price_per_image) == ('gpt-image-2.6-flare-1k', 'shopaikey_openai', '0.02')
for j in json.loads(pathlib.Path(a.jobs).read_text(encoding='utf-8'))['scenes']:
 Image.new('RGB',(320,180),'green').save(pathlib.Path('out/images')/(j['id']+'.png'))
 print('[OK] '+j['id'],flush=True)
print(os.environ.get('SHOPAIKEY_API_KEY',''))
''', encoding="utf-8")
        for i in ["S02", "S02_end", "LOC_05B", "CHAR_KHANG", "CHAR_LANH"]:
            self.image(i)
        self.client.put("/api/review/S02", json={"status": "approved"})
        model = "gpt-image-2.6-flare-1k"
        self.client.put(f"/api/image-models/{model}/price", json={"unit_price": 0.02})
        request = {"ids": ["S02"], "model": model}
        plan = self.client.post("/api/generation/preview", json=request).json()
        for missing in plan["missing"]:
            self.image(missing)
        plan = self.client.post("/api/generation/preview", json=request).json()
        self.assertEqual(plan["cost"], 0.04)
        with patch.dict(os.environ, {"SHOPAIKEY_API_KEY": "private-test-credential"}):
            task = self.client.post("/api/generation/confirm", json={"token": plan["token"]}).json()
            self.assertEqual(self.wait_task(task["id"])["status"], "done")
        self.assertEqual(len(list((self.root / "out/images/_history").glob("*.png"))), 2)
        self.assertEqual(self.desk.read("out/review_status.json")["S02"]["status"], "unreviewed")
        self.assertNotIn("private-test-credential", json.dumps(list(self.desk.events)))
        self.assertFalse(list(self.root.glob("ui-jobs-*.json")))
        self.assertEqual(self.client.post("/api/generation/confirm", json={"token": plan["token"]}).status_code, 409)

    def test_overview_counts_log_results_without_exposing_detail(self):
        config = self.desk.read("config.json")
        config["price_per_image_usd"] = .067
        self.desk.write("config.json", config, backup=False)
        out = self.root / "out"
        out.mkdir()
        (out / "gen_log.csv").write_text("time,id,status,seconds,detail\n1,S01,ok,1,private\n2,S02,error,1,private\n3,S03,missing,0,private\n")
        data = self.client.get("/api/overview").json()
        self.assertEqual(data["logged_generations"], 2)
        self.assertEqual(data["estimated_cost"], .067)
        self.assertNotIn("private", json.dumps(data))

    def test_limits_and_price_changes_are_checked_before_enqueueing(self):
        jobs = self.desk.read("jobs_ep01.json")
        job = next(j for j in jobs["scenes"] if j["id"] == "S65")
        job["refs"] = ["REF1", "REF2", "REF3", "REF4"]
        job["chars"] = []
        self.desk.write("jobs_ep01.json", jobs, backup=False)
        for image_id in job["refs"]:
            self.image(image_id)
        plan = self.client.post("/api/generation/preview", json={"ids": ["S65"], "model": "nano-banana"}).json()
        self.assertIsNone(plan["cost"])
        self.assertEqual(plan["too_many_refs"], [{"id": "S65", "count": 4}])
        response = self.client.post("/api/generation/confirm", json={"token": plan["token"]})
        self.assertEqual(response.status_code, 400)
        model = "nano-banana-2"
        self.client.put(f"/api/image-models/{model}/price", json={"unit_price": 0.0125})
        plan = self.client.post("/api/generation/preview", json={"ids": ["S65"], "model": model}).json()
        self.assertEqual(plan["cost"], 0.0125)
        self.client.put(f"/api/image-models/{model}/price", json={"unit_price": 0.02})
        response = self.client.post("/api/generation/confirm", json={"token": plan["token"]})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.client.get("/api/queue").json(), [])

    def test_default_image_model_persists_and_updates_overview_and_preview(self):
        model = "nano-banana-2"
        bad = self.client.put("/api/image-models/default", json={"model": "gpt-5"})
        self.assertEqual(bad.status_code, 400)
        self.client.put(f"/api/image-models/{model}/price", json={"unit_price": 0.04})
        saved = self.client.put("/api/image-models/default", json={"model": model})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(module.Desk(self.root).models()["default"], model)
        plan = self.client.post("/api/generation/preview", json={"ids": ["S65"]}).json()
        self.assertEqual((plan["model"], plan["provider"], plan["cost"]), (model, "shopaikey_rest", 0.04))
        overview = self.client.get("/api/overview").json()
        self.assertEqual((overview["model"], overview["unit_price"]), (model, 0.04))

    def test_codex_picker_preserves_scene_references_and_reports_missing_cli(self):
        model = module.codex_imagegen.MODEL
        payload = {"ids": ["S01"], "model": model}
        with patch.object(module.codex_imagegen, "executable", return_value=None):
            plan = self.client.post("/api/generation/preview", json=payload).json()
            self.assertIn("Codex CLI", plan["model_unavailable"])
            self.assertEqual(self.client.post("/api/generation/confirm", json={"token": plan["token"]}).status_code, 409)
        with patch.object(module.codex_imagegen, "executable", return_value="codex"):
            self.assertEqual(self.client.put("/api/image-models/default", json={"model": model}).status_code, 200)
            plan = self.client.post("/api/generation/preview", json={"ids": ["S01"]}).json()
            self.assertEqual((plan["provider"], plan["model"], plan["price_source"]), ("codex_imagegen", model, "codex"))
            self.assertEqual(set(plan["missing"]), {"LOC_05B", "CHAR_MEN"})
            self.assertEqual(plan["omitted_references"], {})

    def test_codex_only_imports_png_from_current_thread(self):
        thread = "00000000-0000-4000-8000-000000000001"
        events = [{"type": "thread.started", "thread_id": thread}]
        self.image("older", directory="generated_images/other-session")
        with self.assertRaises(RuntimeError):
            module.codex_imagegen.generated_image(events, self.root)
        self.image("actual", color="blue", directory=f"generated_images/{thread}")
        result = module.codex_imagegen.generated_image(events, self.root)
        self.assertEqual(result.getpixel((0, 0)), (0, 0, 255))

    def test_codex_missing_image_reports_session_and_actual_reply(self):
        thread = "00000000-0000-4000-8000-000000000002"
        events = [{"type": "thread.started", "thread_id": thread},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": "Image tool unavailable."}},
                  {"type": "turn.completed"}]
        with self.assertRaises(RuntimeError) as error:
            module.codex_imagegen.generated_image(events, self.root)
        self.assertIn(thread, str(error.exception))
        self.assertIn("Image tool unavailable.", str(error.exception))
        events.append({"type": "turn.failed", "error": {"message": "Invalid bearer sk-test-token"}})
        self.assertEqual(module.codex_imagegen.diagnostic(events), "Invalid [ĐÃ ẨN]")

    def test_codex_prompt_distinguishes_text_only_from_attached_images(self):
        text_only = module.codex_imagegen.generation_prompt("altar", "16:9", 0)
        self.assertIn("zero input images", text_only)
        self.assertIn("Omit both num_last_images_to_include and referenced_image_paths", text_only)
        with_refs = module.codex_imagegen.generation_prompt("altar", "16:9", 2)
        self.assertIn("num_last_images_to_include=2", with_refs)
        self.assertNotIn("zero input images", with_refs)
        many = module.codex_imagegen.generation_prompt("altar", "16:9", 6)
        self.assertIn("ref-1.png, ref-2.png, ref-3.png, ref-4.png, ref-5.png, ref-6.png", many)

    def enable_z_image(self):
        cfg = self.desk.read("config.json")
        cfg["z_image"]["enabled"] = True
        self.desk.write("config.json", cfg, backup=False)

    def test_disabled_local_model_with_saved_preference(self):
        cfg = self.desk.read("config.json")
        cfg["z_image"]["enabled"] = False
        cfg["provider"] = module.z_image.PROVIDER
        self.desk.write("config.json", cfg, backup=False)
        self.desk.write(module.IMAGE_PREFERENCES, {"model": module.z_image.MODEL}, backup=False)
        catalog = self.client.get("/api/image-models?cached_only=true").json()
        self.assertNotIn(module.z_image.MODEL, [m["id"] for m in catalog["models"]])
        self.assertEqual(catalog["default"], cfg["shopaikey"]["native_model"])
        response = self.client.post("/api/generation/preview", json={"ids": ["S01"], "model": module.z_image.MODEL})
        self.assertEqual(response.status_code, 400)
        cli = subprocess.run([sys.executable, "gen_images.py", "--dry-run"], cwd=self.root, capture_output=True)
        self.assertEqual(cli.returncode, 2)

    def test_local_generation_requires_base_and_explicit_reference_choice(self):
        self.enable_z_image()
        payload = {"ids": ["S01"], "model": "z-image-turbo"}
        with patch.object(module.z_image, "setup_error", return_value=None):
            self.assertEqual(self.client.put("/api/image-models/default", json={"model": payload["model"]}).status_code, 200)
            plan = self.client.post("/api/generation/preview", json={"ids": ["S01"]}).json()
            self.assertEqual((plan["provider"], plan["cost"], plan["missing"]), ("z_image", 0, ["LOC_05B"]))
            self.assertEqual(plan["omitted_references"], {"S01": ["CHAR_MEN"]})
            base = self.image("LOC_05B", directory="assets/locations")
            plan = self.client.post("/api/generation/preview", json=payload).json()
            self.assertEqual(self.client.post("/api/generation/confirm", json={"token": plan["token"]}).status_code, 400)
            self.assertEqual(self.client.put("/api/image-models/z-image-turbo/price", json={"unit_price": 1}).status_code, 400)
            plan = self.client.post("/api/generation/preview", json={**payload, "z_image_base_only": True}).json()
            # Exercise the real queue and CLI while substituting only native inference.
            with (self.root / "z_image.py").open("a", encoding="utf-8") as f:
                f.write("\ndef setup_error(cfg): return None\n"
                        "def generate(cfg, prompt, base):\n"
                        "    assert base.name == 'LOC_05B.png' and prompt\n"
                        "    return Image.open(base).convert('RGB')\n")
            task = self.client.post("/api/generation/confirm", json={"token": plan["token"]}).json()
            self.assertEqual(self.wait_task(task["id"])["status"], "done")
            self.assertEqual(self.desk.image_path("S01").read_bytes(), base.read_bytes())
            self.assertEqual(self.desk.overview()["estimated_cost"], 0)

    def test_missing_local_runtime_does_not_block_cloud(self):
        self.enable_z_image()
        with patch.dict(os.environ, {"Z_IMAGE_RUNTIME": str(self.root / "missing")}):
            plan = self.client.post("/api/generation/preview", json={"ids": ["CHAR_HON"], "model": "z-image-turbo"}).json()
            self.assertIn("sd-cli.exe", plan["model_unavailable"])
            self.assertEqual(self.client.post("/api/generation/confirm", json={"token": plan["token"]}).status_code, 409)
            self.assertFalse(self.desk.get_model("nano-banana")["unavailable"])

    def test_no_channel_log_blocks_generation_until_catalog_rechecks_model(self):
        _, model = module.shopaikey.default_model(self.desk.read("config.json"))
        payload = {"ids": ["S65"], "model": model}
        log = self.root / "out/gen_log.csv"
        log.parent.mkdir()
        with log.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["time", "id", "status", "seconds", "detail"])
            failed_at = datetime.now() - timedelta(seconds=5)
            writer.writerow([failed_at.isoformat(timespec="seconds"), "CHAR_TOAN", "error", 1,
                             f"503 No available channel for model {model} under group cheap"])
        preview = self.client.post("/api/generation/preview", json=payload).json()
        self.assertTrue(preview["model_unavailable"])
        denied = self.client.post("/api/generation/confirm", json={"token": preview["token"]})
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(self.client.get("/api/queue").json(), [])
        report = {"available": {model}, "prices": {}, "notice": None}
        with patch.object(module.shopaikey, "discover", return_value=report):
            refreshed = self.client.get("/api/image-models?refresh=true").json()
        self.assertFalse(next(m for m in refreshed["models"] if m["id"] == model)["unavailable"])
        self.assertIsNone(self.client.post("/api/generation/preview", json=payload).json()["model_unavailable"])

    def test_discovery_merges_account_models_and_public_per_call_prices(self):
        def get(url, headers=None):
            if url.endswith("/v1/models"):
                self.assertEqual(headers, {"Authorization": "Bearer key-for-test"})
                return json.dumps({"data": [{"id": "gpt-image-2.5"}, {"id": "gpt-5"}]})
            if url.endswith("/v1beta/models"):
                self.assertEqual(headers, {"x-goog-api-key": "key-for-test"})
                return json.dumps({"models": [{"name": "models/gemini-2.5-flash-image"}]})
            self.assertIsNone(headers)
            return """<div>gpt-image-2.5 <b>OpenAI</b> 2 kênh <span>Lần</span> 819 ₫ <span>$0.2520</span></div>
                      <div>nano-banana-2 <b>Google</b> 1 kênh Lần 20 ₫ <span>$0.01/1M</span></div>"""

        (self.root / ".env.local").write_text("SHOPAIKEY_API_KEY=key-for-test\n")
        with patch.dict(os.environ, {"SHOPAIKEY_API_KEY": ""}), patch.object(module.shopaikey, "get", side_effect=get):
            payload = self.client.get("/api/image-models").json()
        models = {m["id"]: m for m in payload["models"]}
        self.assertNotIn("gpt-5", models)
        self.assertTrue(models["gemini-2.5-flash-image"]["verified"])
        self.assertTrue(payload["key_configured"])
        self.assertEqual(payload["connection_checks"]["gemini"], {"status": "ok", "image_models": 1})
        self.assertEqual(models["gpt-image-2.5"]["unit_price"], 0.252)
        self.assertEqual(models["gpt-image-2.5"]["price_source"], "public")
        self.assertIsNone(models["nano-banana-2"]["unit_price"])
        self.assertNotIn("key-for-test", json.dumps(payload))

    def test_model_settings_remains_available_when_shopaikey_is_offline(self):
        with patch.dict(os.environ, {"SHOPAIKEY_API_KEY": "key-for-test"}), patch.object(
            module.shopaikey, "get", side_effect=URLError("offline")
        ):
            response = self.client.get("/api/image-models?refresh=true")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["key_configured"])
        self.assertTrue(response.json()["notice"])
        self.assertTrue(response.json()["models"])

    def test_model_catalog_distinguishes_gemini_failure_from_openai_success(self):
        def get(url, headers=None):
            if url.endswith("/v1/models"):
                return json.dumps({"data": [{"id": "gpt-image-2.5"}, {"id": "gemini-2.5-flash-image"}]})
            if url.endswith("/v1beta/models"):
                raise HTTPError(url, 403, "Forbidden", None, None)
            return ""

        with patch.dict(os.environ, {"SHOPAIKEY_API_KEY": "key-for-test"}), patch.object(module.shopaikey, "get", side_effect=get):
            payload = self.client.get("/api/image-models?refresh=true").json()
        checks = payload["connection_checks"]
        self.assertEqual(checks["openai"], {"status": "ok", "image_models": 1})
        self.assertEqual(checks["gemini"], {"status": "http_error", "http_status": 403, "image_models": 0})
        models = {m["id"]: m for m in payload["models"]}
        self.assertTrue(models["gpt-image-2.5"]["verified"])
        self.assertFalse(models["gemini-2.5-flash-image"]["verified"])

    def test_nano_banana_21_gemini_id_has_group_price_and_native_route(self):
        model = "gemini-nano-banana-2.1"
        preview = self.client.post("/api/generation/preview", json={"ids": ["CHAR_TOAN"], "model": model}).json()
        self.assertEqual((preview["model"], preview["provider"]), (model, "shopaikey_native"))
        self.assertEqual((preview["unit_price"], preview["price_group"]), (0.21, "Gemini API"))
        self.assertEqual(module.shopaikey.model_route("nano-banana-2.1"), ("shopaikey_rest", 5))
        html = f"<div>{model} Google <span>3 kênh</span><b>Hoạt động tốt</b><span>LẦN</span> 683 đ $0.2100</div>"
        self.assertEqual(module.shopaikey.published_prices(html), {model: 0.21})
        payload = json.dumps({"models": [{"name": f"models/{model}"}]})
        with patch.object(module.shopaikey, "get", return_value=payload):
            discovered = module.shopaikey.discover("key-for-test")
        self.assertIn(model, discovered["available"])

    def test_native_shop_request_sends_base_as_inline_png(self):
        try:
            import httpx
        except ModuleNotFoundError:
            import httpx2 as httpx
        from google import genai
        from google.genai import types

        gen_spec = importlib.util.spec_from_file_location("test_generator", self.root / "gen_images.py")
        generator = importlib.util.module_from_spec(gen_spec)
        gen_spec.loader.exec_module(generator)
        model = "gemini-nano-banana-2.1"
        self.image("LOC_01A", color="red")
        job = self.desk.jobs()["LOC_01A_SANG"]

        def send(request):
            self.assertEqual(request.url.path, f"/v1beta/models/{model}:generateContent")
            content, = json.loads(request.content)["contents"]
            self.assertEqual(content["role"], "user")
            base, prompt = content["parts"]
            self.assertIn(job["prompt"], prompt["text"])
            blob = base["inlineData"]
            self.assertEqual(blob["mimeType"], "image/png")
            with Image.open(io.BytesIO(base64.b64decode(blob["data"]))) as sent:
                with Image.open(generator.find_image("LOC_01A")) as original:
                    self.assertEqual(sent.tobytes(), original.convert("RGB").tobytes())
            return httpx.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [base]}}]})

        with httpx.Client(transport=httpx.MockTransport(send)) as http:
            options = types.HttpOptions(base_url="https://provider.invalid", api_version="v1beta", httpx_client=http)
            with genai.Client(api_key="key-for-test", http_options=options) as client:
                output = generator.generate(client, model, generator.build_contents(job, {}), provider="shopaikey_native")
        self.assertEqual(output.getpixel((0, 0)), (255, 0, 0))

    def test_rest_request_uses_selected_model_and_correct_image_endpoint(self):
        gen_spec = importlib.util.spec_from_file_location("test_generator", self.root / "gen_images.py")
        generator = importlib.util.module_from_spec(gen_spec)
        gen_spec.loader.exec_module(generator)
        image = Image.new("RGB", (16, 9), "red")
        buf = io.BytesIO()
        image.save(buf, "PNG")
        encoded = base64.b64encode(buf.getvalue()).decode()
        calls = []

        def post(url, **kwargs):
            calls.append((url, kwargs["json"]))
            return SimpleNamespace(status_code=200, json=lambda: {"data": [{"b64_json": encoded}]})

        with patch.dict(os.environ, {"SHOPAIKEY_API_KEY": "key-for-test"}), patch.dict(sys.modules, {"requests": SimpleNamespace(post=post)}):
            for model, provider in [("nano-banana-2", "shopaikey_rest"), ("gpt-image-2.5", "shopaikey_openai")]:
                output = generator.generate_rest(model, [image, "A scene"], provider)
                self.assertEqual(output.size, (16, 9))
        self.assertEqual([call[0] for call in calls], [
            "https://api.shopaikey.com/images/google/generations",
            "https://api.shopaikey.com/images/openai/generations",
        ])
        self.assertEqual([call[1]["model"] for call in calls], ["nano-banana-2", "gpt-image-2.5"])
        self.assertTrue(all(len(body["image_urls"]) == 1 for _, body in calls))

    def test_cli_stops_batch_after_first_no_channel_error(self):
        spec = importlib.util.spec_from_file_location("test_generator_batch", self.root / "gen_images.py")
        generator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(generator)
        model = "nano-banana-2"
        command = ["gen_images.py", "--ids", "CHAR_TOAN,CHAR_HON", "--provider", "shopaikey_rest", "--model", model]
        error = RuntimeError(f"503 No available channel for model {model} under group cheap")
        with (
            patch.object(sys, "argv", command),
            patch.object(generator, "generate_rest", side_effect=error) as generate,
            patch.object(generator.time, "sleep") as sleep,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(generator.main(), 1)
        generate.assert_called_once()
        sleep.assert_not_called()

    def test_native_timeout_releases_queue_without_resending_paid_request(self):
        requests_received = []
        release = threading.Event()

        class SlowProvider(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                requests_received.append(self.path)
                release.wait(5)
                self.close_connection = True

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), SlowProvider) as provider:
            cfg = self.desk.read("config.json")
            cfg["shopaikey"].update(base_url=f"http://127.0.0.1:{provider.server_port}", timeout_sec=0.4)
            self.desk.write("config.json", cfg, backup=False)
            thread = threading.Thread(target=provider.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.dict(os.environ, {"SHOPAIKEY_API_KEY": "local-test-key", "NO_PROXY": "127.0.0.1"}):
                    plan = self.client.post("/api/generation/preview", json={"ids": ["CHAR_HON", "CHAR_TOAN"]}).json()
                    task = self.client.post("/api/generation/confirm", json={"token": plan["token"]}).json()
                    following = self.client.post("/api/queue", json={"kind": "dry-run"}).json()
                    self.assertEqual(self.wait_task(task["id"])["status"], "failed")
                    self.assertEqual(self.wait_task(following["id"])["status"], "done")
            finally:
                release.set()
                provider.shutdown()
                thread.join()

        self.assertEqual(len(requests_received), 1)
        with self.desk.path("out/gen_log.csv").open(encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([(r["id"], r["status"]) for r in rows], [("CHAR_HON", "error")])
        self.assertIn("timeout", rows[0]["detail"].lower())
        self.assertIsNone(self.desk.image_path("CHAR_HON"))

    def test_rejects_cross_origin_arbitrary_commands_and_paths(self):
        self.assertEqual(self.client.post("/api/queue", json={"kind": "dry-run"}, headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.client.post("/api/queue", json={"kind": "shell", "command": "echo bad"}).status_code, 422)
        self.assertEqual(self.client.get("/api/catalog", headers={"Host": "evil.example"}).status_code, 400)
        self.assertEqual(self.client.get("/api/images/not_found/file").status_code, 404)
        self.assertEqual(self.client.post("/api/queue", json={"kind": "clip", "scene": "../../etc/passwd"}).status_code, 404)

    def test_episode_creation_and_media_isolation(self):
        shared = self.image("CHAR_KHANG", directory="assets/characters")
        self.image("LOC_01A", directory="assets/locations")
        old_image = self.image("S01")
        original = self.desk.path("jobs_ep01.json").read_bytes()
        response = self.client.post("/api/episodes", json={"title": "Tập mới"})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), {"id": "ep02", "title": "Tập mới"})
        self.assertEqual([item["id"] for item in self.client.get("/api/episodes").json()], ["ep01", "ep02"])
        params = {"episode": "ep02"}
        self.assertEqual(self.client.get("/api/catalog", params=params).json()["scenes"], [])
        self.assertEqual(self.client.get("/api/catalog", params={"episode": "ep03"}).status_code, 404)
        self.assertEqual(self.client.get("/api/catalog", params={"episode": "../ep02"}).status_code, 404)
        data = {"duration": 5, "prompt": "Khang nhìn ra sân", "end_prompt": "Khang quay vào",
                "base": "LOC_01A", "chars": ["KHANG"]}
        scene = self.client.post("/api/scenes", params=params, json=data)
        self.assertEqual(scene.status_code, 201)
        self.assertEqual(scene.json()["id"], "S01")
        detail = self.client.get("/api/images/S01_end", params=params).json()
        self.assertEqual(detail["job"]["base"], "S01")
        self.assertEqual(detail["references"][-1]["id"], "CHAR_KHANG")
        self.assertEqual(self.client.get(detail["references"][-1]["url"]).content, shared.read_bytes())
        self.assertEqual(self.client.get("/api/images/S01/file", params=params).status_code, 404)
        new_image = self.image("S01", color="green", directory="episodes/ep02/out/images")
        scene_catalog = self.client.get("/api/catalog", params=params).json()["scenes"][0]
        self.assertEqual(scene_catalog["seq"], [["S01", 0.5], ["S01_end", 0.5]])
        self.assertEqual(self.client.get(scene_catalog["url"]).content, new_image.read_bytes())
        self.assertEqual(self.client.get("/api/images/S01/file").content, old_image.read_bytes())
        self.assertEqual(self.desk.path("jobs_ep01.json").read_bytes(), original)
        task = self.client.post("/api/queue", params=params, json={"kind": "dry-run"}).json()
        self.assertEqual(self.wait_task(task["id"], "ep02")["status"], "done")
        self.assertEqual(self.client.get("/api/queue").json(), [])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    def test_episode_renders_with_its_uploaded_narration(self):
        params = {"episode": self.client.post("/api/episodes", json={"title": "Tên tập 2"}).json()["id"]}
        response = self.client.post("/api/scenes", params=params, json={
            "mode": "card", "duration": 0.5, "title": "Tập 2", "text": "Lời mở đầu",
        })
        self.assertEqual(response.status_code, 201)
        audio = subprocess.check_output(["ffmpeg", "-v", "error", "-f", "lavfi",
                                         "-i", "sine=frequency=440:duration=0.35", "-f", "mp3", "-"])
        endpoint = "/api/narration"
        headers = {"Content-Type": "audio/mpeg"}
        self.assertEqual(self.client.put(endpoint, params=params, headers=headers, content=b"text").status_code, 400)
        self.assertEqual(self.client.put(endpoint, params=params, headers=headers, content=audio).status_code, 200)
        task = self.client.post("/api/queue", params=params, json={"kind": "roughcut"}).json()
        self.assertEqual(self.wait_task(task["id"], "ep02")["status"], "done")
        overview = self.client.get("/api/overview", params=params).json()
        self.assertTrue(overview["has_narration"])
        self.assertEqual(self.client.get(overview["roughcut"], headers={"Range": "bytes=0-31"}).status_code, 206)
        draft = self.root / "episodes/ep02/out/roughcut_ep02.mp4"
        tracks = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type",
                                          "-of", "csv=p=0", str(draft)], text=True).splitlines()
        self.assertEqual(tracks, ["video", "audio"])
        self.assertFalse((self.root / "out/roughcut_ep01.mp4").exists())
        self.assertFalse((self.root / "audio/narration.mp3").exists())

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg is not installed")
    def test_real_clip_and_roughcut_render(self):
        self.image("S01")
        self.desk.write("effects_ep01.json", {"fps": 12, "scenes": [
            {"scene": "S01", "type": "NỀN", "duration": 0.25, "seq": [["S01", 1]], "fx": []}
        ]}, backup=False)
        task = self.client.post("/api/queue", json={"kind": "clip", "scene": "S01"}).json()
        self.assertEqual(self.wait_task(task["id"])["status"], "done")
        clip = self.root / "out/clips/S01.mp4"
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "stream=width,height,nb_frames", "-of", "json", str(clip)],
                               capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(probe.stdout)["streams"][0], {"width": 1920, "height": 1080, "nb_frames": "6"})
        self.assertEqual(self.client.get("/api/clips/S01", headers={"Range": "bytes=0-31"}).status_code, 206)
        self.client.put("/api/scenes/S01/effects", json={"duration": 0.5, "fx": []}).raise_for_status()
        task = self.client.post("/api/queue", json={"kind": "roughcut"}).json()
        self.assertEqual(self.wait_task(task["id"])["status"], "done")
        draft = self.root / "out/roughcut_ep01.mp4"
        frames = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                          "-show_entries", "stream=nb_frames", "-of", "csv=p=0", str(draft)])
        self.assertEqual(int(frames), 12)
        original = draft.read_bytes()
        spec = self.desk.read("effects_ep01.json")
        spec["scenes"].append({"scene": "S02", "duration": 1, "seq": [["S02", 1]]})
        self.desk.write("effects_ep01.json", spec)
        task = self.client.post("/api/queue", json={"kind": "roughcut"}).json()
        self.assertEqual(self.wait_task(task["id"])["status"], "failed")
        self.assertEqual(draft.read_bytes(), original)

    def test_sse_replays_events_after_last_seen_id(self):
        self.desk.emit("log", text="dòng đầu")
        self.desk.emit("log", text="dòng tiếp")
        endpoint = next(r.endpoint for r in self.app.routes if r.path == "/api/events")

        class Request:
            headers = {"last-event-id": "1"}

            async def is_disconnected(self):
                return False

        async def check():
            response = await endpoint(Request(), self.desk)
            frame = await anext(response.body_iterator)
            self.assertIn("id: 2", frame)
            self.assertIn("event: log", frame)
            self.assertIn("dòng tiếp", frame)
            self.assertNotIn("dòng đầu", frame)
            await response.body_iterator.aclose()

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
