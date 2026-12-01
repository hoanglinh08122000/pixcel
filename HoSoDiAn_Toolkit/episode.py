"""Paths for one episode in the shared production workspace."""
import re
from pathlib import Path


EPISODE_ID = re.compile(r"ep(?:0[1-9]|[1-9][0-9]+)\Z")


class Episode:
    def __init__(self, root, episode_id="ep01"):
        if not EPISODE_ID.fullmatch(episode_id):
            raise ValueError("Mã tập không hợp lệ.")
        self.id = episode_id
        self.root = Path(root).resolve()
        self.home = self.root if episode_id == "ep01" else self.root / "episodes" / episode_id
        self.jobs = self.home / ("jobs_ep01.json" if episode_id == "ep01" else "jobs.json")
        self.effects = self.home / ("effects_ep01.json" if episode_id == "ep01" else "effects.json")
        self.out = self.home / "out"
        self.draft = self.out / f"roughcut_{episode_id}.mp4"

    def narration(self, config):
        name = config.get("narration", "audio/narration.mp3") if self.id == "ep01" else "audio/narration.mp3"
        return self.home / name
