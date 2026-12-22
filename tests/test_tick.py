"""이어 부르기(tick.py)와 실패 알림(alert.py) 시험. 진짜 GitHub 은 부르지 않음."""
from __future__ import annotations

import heapq
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from helpers import ROOT

import tick

NOW = 1_800_000_000.0
MINUTE = 60


def stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def env(number: int = 10, ref: str = "refs/heads/main") -> dict:
    return {
        "GITHUB_REPOSITORY": "someone/some-bot", "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REF": ref,
        "GITHUB_RUN_ID": str(number), "GITHUB_RUN_NUMBER": str(number),
        "GITHUB_WORKFLOW_REF": f"someone/some-bot/.github/workflows/metaculus-bot.yml@{ref}",
    }


class FakeGitHub:
    """실행 번호를 실행 id 로도 씀."""

    def __init__(self, timer: int | None = 30, private: bool = False) -> None:
        self.timer, self.private, self.now = timer, private, NOW
        self.runs: dict[int, dict] = {}
        self.dispatched: list[dict] = []
        self.on_new = lambda number: None

    def add(self, number: int, status: str = "waiting", ended: float | None = None, started: float | None = None,
            title: str = "예측", branch: str = "main") -> None:
        self.runs[number] = {
            "run_number": number, "status": status, "display_title": title, "head_branch": branch,
            "run_started_at": stamp(self.now if started is None else started), "ended": ended,
        }

    def call(self, path: str, body: dict | None = None) -> dict:
        if path == "":
            return {"private": self.private, "default_branch": "main"}
        if path == "/environments/tick":
            if self.timer is None:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            return {"protection_rules": [{"type": "branch_policy"}, {"type": "wait_timer", "wait_timer": self.timer}]}
        if path == "/actions/workflows/metaculus-bot.yml/runs?per_page=100":
            return {"workflow_runs": [dict(self.runs[n]) for n in sorted(self.runs, reverse=True)[:100]]}
        if path == "/actions/workflows/metaculus-bot.yml/dispatches":
            self.dispatched.append(body)
            number = max(self.runs) + 1
            self.add(number, "queued")
            self.on_new(number)
            return {}
        run = self.runs[int(path.split("/")[3].split("?")[0])]
        if "/jobs" in path:
            ended = run["ended"]
            return {"jobs": [{"name": "tick", "completed_at": None},
                             {"name": "bot", "completed_at": ended and stamp(ended), "conclusion": "failure"}]}
        return run


def one(github: FakeGitHub, number: int = 10, **kwargs) -> str:
    return tick.run(github, env(number, **kwargs), github.now)


class 부를지_말지(unittest.TestCase):
    def ready(self, waited: float = 30, **kwargs) -> FakeGitHub:
        github = FakeGitHub(**kwargs)
        github.add(10, "in_progress", ended=NOW - waited * MINUTE, started=NOW - waited * MINUTE - 15)
        return github

    def test_다_기다렸으면_진짜_대회로_하나만_부름(self):
        github = self.ready()
        one(github)
        # test_area 를 안 넘기면 기본값 true 라서 시험장만 돌게 됨
        self.assertEqual(github.dispatched, [{"ref": "main", "inputs": {"test_area": "false"}}])

    def test_타이머가_안_켜져_있으면_안_부르고_안내함(self):
        for timer in (None, 0, 3):
            github = self.ready(waited=timer or 0.2, timer=timer)
            text = one(github)
            self.assertEqual(github.dispatched, [])
            self.assertIn("https://github.com/someone/some-bot/settings/environments", text)
            self.assertIn("30", text)

    def test_봇이_오래_돈_뒤라도_타이머가_꺼져_있으면_안_부름(self):
        for timer, count in ((None, 0), (0, 0), (30, 1)):  # 켜져 있고 실행 시작부터 센 경우만 인정
            github = FakeGitHub(timer=timer)
            github.add(10, "in_progress", ended=NOW - 5, started=NOW - 50 * MINUTE)
            one(github)
            self.assertEqual(len(github.dispatched), count, timer)

    def test_이미_기다리는_실행이_있으면_안_부름(self):
        for status in ("waiting", "queued", "in_progress", "pending", "requested"):
            github = self.ready()
            github.add(11, status)
            self.assertIn("#11", one(github))
            self.assertEqual(github.dispatched, [])

    def test_줄을_안_잇는_실행은_세지_않음(self):
        github = self.ready()
        github.add(9, "waiting")  # 나보다 먼저 만들어진 실행은 스스로 물러남
        github.add(11, "completed")
        github.add(12, "in_progress", title=tick.TEST_TITLE)
        github.add(13, "waiting", branch="other")
        one(github)
        self.assertEqual(len(github.dispatched), 1)

    def test_비공개면_안_부름(self):
        github = self.ready(private=True)
        self.assertIn("비공개", one(github))
        self.assertEqual(github.dispatched, [])

    def test_다른_가지에서는_안_부름(self):
        github = self.ready()
        one(github, ref="refs/heads/other")
        self.assertEqual(github.dispatched, [])


class 줄(unittest.TestCase):
    """시간을 빨리 돌려 며칠 치를 흉내 냄."""

    def simulate(self, starts: list[float], minutes: float, timer: int = 30, bot_minutes=lambda n: 0.3) -> FakeGitHub:
        github = FakeGitHub(timer=timer)
        github.runs[0] = {"run_number": 0, "status": "completed", "display_title": "", "head_branch": "main"}
        events: list[tuple] = []
        self.log: list[tuple[float, int]] = []  # 실행이 만들어진 시각(분)과 그때 살아 있는 실행 수
        begin = github.now

        def born(number: int) -> None:
            alive = sum(r["status"] != "completed" for r in github.runs.values())
            self.log.append(((github.now - begin) / MINUTE, alive))
            ended = github.now + bot_minutes(number) * MINUTE
            github.runs[number].update(status="waiting", ended=ended)
            heapq.heappush(events, (ended + timer * MINUTE + 5, 1, number))

        github.on_new = born
        for start in starts:
            heapq.heappush(events, (begin + start * MINUTE, 0, 0))
        while events and events[0][0] <= begin + minutes * MINUTE:
            github.now, kind, number = heapq.heappop(events)
            if kind == 0:
                number = max(github.runs) + 1
                github.add(number, "queued")
                born(number)
            else:
                github.runs[number]["status"] = "in_progress"
                one(github, number)
                github.runs[number]["status"] = "completed"
        return github

    def alive(self, github: FakeGitHub) -> int:
        return sum(r["status"] != "completed" for r in github.runs.values())

    def test_한_번_켜면_30분마다_하나씩_이어짐(self):
        github = self.simulate([0], 24 * 60)
        gaps = [b[0] - a[0] for a, b in zip(self.log, self.log[1:])]
        self.assertGreaterEqual(len(self.log), 46)
        self.assertTrue(all(30 <= gap <= 31 for gap in gaps))
        self.assertEqual(self.alive(github), 1)

    def test_타이머가_꺼져_있으면_한_번_돌고_멈춤(self):
        github = self.simulate([0], 24 * 60, timer=0)
        self.assertEqual((len(self.log), self.alive(github)), (1, 0))

    def test_여러_줄이_생겨도_하나로_줄어듦(self):
        for starts in ([0, 0], [0, 0.05], [0, 15], [0, 10, 20], [0, 30.38], [0, 30.4], [0, 1, 2, 3, 4]):
            github = self.simulate(starts, 24 * 60)
            self.assertEqual(self.alive(github), 1, starts)
            late = [t for t, _ in self.log if t > 120]
            self.assertTrue(all(29 <= b - a <= 32 for a, b in zip(late, late[1:])), starts)
            self.assertGreater(len(late), 40, starts)

    def test_두_실행이_같은_순간에_봐도_둘_다_물러나거나_둘_다_부르지_않음(self):
        github = FakeGitHub()
        for number in (10, 11):
            github.add(number, "in_progress", ended=NOW - 30 * MINUTE)
        answers = [tick.decide(github, env(n), NOW)[0] for n in (10, 11)]
        self.assertEqual(answers, [False, True])

    def test_예약이_다시_살아나도_쌓이지_않고_예약이_죽어도_이어짐(self):
        for every in (10, 30, 60):
            github = self.simulate([0, *range(13, 600, every)], 24 * 60)
            self.assertLessEqual(max(count for _, count in self.log), 5)
            self.assertEqual(self.alive(github), 1)
            late = [t for t, _ in self.log if t > 660]
            self.assertTrue(all(29 <= b - a <= 32 for a, b in zip(late, late[1:])))
            self.assertGreater(len(late), 20)

    def test_봇이_실패하거나_오래_걸려도_이어짐(self):
        # FakeGitHub 의 봇 작업은 늘 conclusion 이 failure 임
        github = self.simulate([0], 24 * 60, bot_minutes=lambda n: 50 if n % 3 == 0 else 0.3)
        self.assertGreater(len(self.log), 25)
        self.assertEqual(self.alive(github), 1)


class 진짜처럼_부르기(unittest.TestCase):
    """tick.py 를 GitHub 처럼 따로 실행함."""

    def go(self, broken: int = 0, always: int = 0) -> tuple[subprocess.CompletedProcess, list]:
        fake, seen = FakeGitHub(), []
        fake.now = tick.time.time()
        fake.add(10, "in_progress", ended=fake.now - 31 * MINUTE)
        left = [broken]

        class Handler(BaseHTTPRequestHandler):
            def answer(self, body=None):
                seen.append((self.command, self.path, self.headers["Authorization"]))
                code, out = 200, {}
                if always or left[0]:
                    left[0] -= 1
                    code = always or 502
                else:
                    out = fake.call(self.path.removeprefix("/repos/someone/some-bot"), body)
                    code = 204 if body else 200
                self.send_response(code)
                data = b"" if code == 204 else json.dumps(out).encode()
                if data:
                    self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.answer()

            def do_POST(self):
                self.answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            done = subprocess.run(
                [sys.executable, "-S", "tick.py"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60,
                env={"PATH": os.environ["PATH"], "PYTHONIOENCODING": "utf-8", "NO_PROXY": "*", **env(),
                     "GITHUB_API_URL": f"http://127.0.0.1:{server.server_port}", "GITHUB_TOKEN": "fake-token-123456"},
            )
        finally:
            server.shutdown()
            server.server_close()
        self.sent = fake.dispatched
        return done, seen

    def test_잠깐_고장_나도_다시_해서_부름(self):
        done, seen = self.go(broken=1)
        self.assertEqual((done.returncode, len(self.sent)), (0, 1), done.stdout + done.stderr)
        self.assertEqual({auth for *_, auth in seen}, {"Bearer fake-token-123456"})
        self.assertNotIn("fake-token", done.stdout + done.stderr)

    def test_권한이_없으면_실패로_끝나_다음_작업이_다시_해_봄(self):
        done, _ = self.go(always=403)
        self.assertEqual((done.returncode, self.sent), (1, []))
        self.assertIn("HTTP 403", done.stdout)


class 실패_알림(unittest.TestCase):
    def test_계속_실패해도_하루_한_번만_실패로_끝남(self):
        import alert

        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "output"
            for hour, outcomes, expected in ((0, "success skipped skipped skipped", "false"), (0, "success success failure skipped", "true"),
                                             (0.5, "failure skipped skipped skipped", "false"), (24, "success success success failure", "true")):
                output.write_text("")
                settings = {"BOT_STATE_DIR": folder, "GITHUB_OUTPUT": str(output), "BOT_OUTCOMES": outcomes}
                with mock.patch.dict(os.environ, settings), mock.patch("time.time", return_value=NOW + hour * 3600), mock.patch("builtins.print"):
                    alert.main()
                self.assertEqual(output.read_text(), f"fail={expected}\n", (hour, outcomes))


class 작업_파일(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import yaml

        cls.flow = yaml.safe_load((ROOT / ".github/workflows/metaculus-bot.yml").read_text("utf-8"))
        cls.jobs = cls.flow["jobs"]

    def test_봇이_실패해도_기다리고_공개일_때만_기다림(self):
        job = self.jobs[tick.ENVIRONMENT]
        self.assertEqual(job["needs"], tick.BOT_JOB)
        self.assertEqual(job["if"], "${{ !cancelled() && github.repository_visibility == 'public' && inputs.test_area != true }}")

    def test_타이머로_기다리고_배포_기록은_안_남김(self):
        for name in ("tick", "tick-again"):
            self.assertEqual(self.jobs[name]["environment"], {"name": tick.ENVIRONMENT, "deployment": False})
            self.assertEqual(self.jobs[name]["permissions"], {"actions": "write", "contents": "read"})
        self.assertNotIn("sleep", str(self.flow))

    def test_봇은_한_번에_하나씩이고_기다리는_동안은_자리를_안_잡음(self):
        self.assertNotIn("concurrency", self.flow)
        self.assertEqual(self.jobs["bot"]["concurrency"], {"group": "metaculus-bot", "queue": "max"})
        self.assertNotIn("concurrency", self.jobs["tick"])
        self.assertEqual(self.flow["permissions"], {"contents": "read"})

    def test_시험장_이름이_서로_같음(self):
        self.assertIn(f"'{tick.TEST_TITLE}'", self.flow["run-name"])

    def test_실패는_알림_단계로만_나감(self):
        steps = self.jobs["bot"]["steps"]
        for step in steps:
            if step.get("id") in ("check", "python", "install", "forecast"):
                self.assertIs(step["continue-on-error"], True)
                self.assertIn(f"steps.{step['id']}.outcome", str(steps))


if __name__ == "__main__":
    unittest.main()
