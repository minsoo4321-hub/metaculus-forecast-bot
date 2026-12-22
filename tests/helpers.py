from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from fake_server import BOT_TOKEN, FakeServer  # noqa: E402

FREE_KEY = "fake-openrouter-free-key-000"
SPONSORED_KEY = "fake-openrouter-sponsored-key-111"
GROQ_KEY = "fake-groq-key-444"


class Rig:
    """흉내 낸 서버를 띄우고 check.py 와 bot.py 를 GitHub 처럼 따로따로 실행함."""

    def __init__(self, posts=None, config: dict | None = None, **env) -> None:
        self.server = FakeServer(posts)
        self.folder = tempfile.TemporaryDirectory()
        base = Path(self.folder.name)
        settings = json.loads((ROOT / "config.json").read_text("utf-8"))
        settings.update(model_retry_wait_seconds=0, metaculus_seconds_between_requests=0,
                        seconds_between_calls={"sponsored": 0, "free": 0, "paid": 0})
        settings.update(config or {})
        (base / "config.json").write_text(json.dumps(settings), "utf-8")
        self.state_path = base / "state" / "state.json"
        self.output = base / "github_output"
        keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "SSL_CERT_FILE")}
        self.env = {
            **keep, "PYTHONIOENCODING": "utf-8", "NO_PROXY": "*", "BOT_CONFIG": str(base / "config.json"),
            "BOT_STATE_DIR": str(base / "state"), "GITHUB_OUTPUT": str(self.output), "BOT_CHECK_WAIT": "0",
            "METACULUS_API_BASE_URL": f"{self.server.url}/api", "METACULUS_TOKEN": BOT_TOKEN,
            "OPENROUTER_API_BASE": f"{self.server.url}/openrouter/v1",
            "GROQ_API_BASE": f"{self.server.url}/groq/v1",  # 진짜 Groq 로 안 나가게 늘 넣음
            "OPENROUTER_API_KEY": FREE_KEY, **env,
        }
        self.env = {k: v for k, v in self.env.items() if v is not None}
        self.log = ""

    def __enter__(self) -> "Rig":
        return self

    def __exit__(self, *_) -> None:
        self.server.close()
        self.folder.cleanup()

    def _run(self, args: list[str]) -> subprocess.CompletedProcess:
        done = subprocess.run([sys.executable, *args], env=self.env, cwd=ROOT, capture_output=True, text=True,
                              encoding="utf-8", timeout=180)
        self.log += done.stdout + done.stderr
        return done

    def check(self) -> dict:
        self.output.write_text("")
        done = self._run(["-S", "check.py"])  # -S: 설치한 패키지를 아예 못 쓰게 함
        out = dict(line.split("=") for line in self.output.read_text().split())
        return {"code": done.returncode, "text": done.stdout + done.stderr, **out}

    def bot(self) -> dict:
        done = self._run(["bot.py"])
        return {"code": done.returncode, "text": done.stdout + done.stderr}

    def state(self) -> dict:
        return json.loads(self.state_path.read_text("utf-8"))

    def edit_state(self, **changes) -> None:
        self.state_path.write_text(json.dumps({**self.state(), **changes}), "utf-8")
