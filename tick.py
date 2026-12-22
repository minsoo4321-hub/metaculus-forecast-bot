"""30분 기다린 뒤 다음 실행을 부름. 표준 라이브러리만 씀.

기다리는 일은 GitHub 환경(environment) tick 의 대기 타이머가 함. 이 파일은 기다림이 끝난 뒤 몇 초만 돌면서
다음을 불러도 되는지 보고, 되면 같은 작업 파일을 workflow_dispatch 로 부름.

줄이 하나로 유지되는 까닭: 나보다 늦게 만들어진 실행이 아직 살아 있으면 내가 물러남. 가장 늦은 실행은
물러날 상대가 없으므로 줄이 다 끊기지는 않고, 나머지는 모두 물러나므로 하나만 남음.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

MIN_WAIT_MINUTES = 20  # 이보다 짧게 기다렸으면 타이머가 안 켜진 것으로 봄 (타이머는 30분으로 맞춤)
ENVIRONMENT = "tick"
BOT_JOB = "bot"
TEST_TITLE = "시험장"  # 작업 파일의 run-name 과 같아야 함. 시험장 실행은 다음을 부르지 않으므로 세지 않음


class GitHub:
    waits = (2, 5, 10)  # 잠깐 막힌 것이면 다시 해 봄

    def __init__(self) -> None:
        self.base = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}"
        self.token = os.environ["GITHUB_TOKEN"]

    def call(self, path: str, body: dict | None = None) -> dict:
        request = urllib.request.Request(
            self.base + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "forecast-bot-tick/1.0"},
        )
        for wait in (*self.waits, None):
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return json.loads(response.read() or b"{}")
            except urllib.error.HTTPError as error:
                if wait is None or (error.code < 500 and error.code != 429):
                    raise
            except (OSError, ValueError):
                if wait is None:
                    raise
            time.sleep(wait)
        raise AssertionError


def minutes_since(stamp: str, now: float) -> float:
    return (now - datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()) / 60


def timer_minutes(github) -> int:
    try:
        rules = github.call(f"/environments/{ENVIRONMENT}").get("protection_rules") or []
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return 0
        raise
    return max((rule.get("wait_timer") or 0 for rule in rules), default=0)


def waited_enough(github, run_id: str, now: float) -> bool:
    jobs = github.call(f"/actions/runs/{run_id}/jobs?per_page=100")["jobs"]
    ended = next((job["completed_at"] for job in jobs if job["name"] == BOT_JOB and job.get("completed_at")), None)
    if ended and minutes_since(ended, now) >= MIN_WAIT_MINUTES:
        return True
    # 봇이 오래 돌았고 GitHub 이 타이머를 실행 시작부터 셌다면 봇이 끝난 뒤로는 짧을 수 있음.
    # 타이머가 정말 켜져 있고 실행 시작부터 충분히 지났을 때만 인정함
    if timer_minutes(github) < MIN_WAIT_MINUTES:
        return False
    started = github.call(f"/actions/runs/{run_id}")["run_started_at"]
    return minutes_since(started, now) >= MIN_WAIT_MINUTES


def newer_run(runs: list[dict], my_number: int, branch: str) -> int | None:
    """나보다 늦게 만들어졌고 아직 안 끝난 실행의 번호. 이 실행이 줄을 이어 감."""
    numbers = [
        run["run_number"] for run in runs
        if run["status"] != "completed" and run["run_number"] > my_number
        and run["head_branch"] == branch and run["display_title"] != TEST_TITLE
    ]
    return max(numbers, default=None)


def decide(github, env, now: float) -> tuple[bool, str]:
    """(다음을 부를지, 까닭)"""
    repository = github.call("")
    if repository["private"]:
        return False, "비공개 저장소라 다음을 부르지 않음"
    branch = repository["default_branch"]
    if env["GITHUB_REF"] != f"refs/heads/{branch}":
        return False, f"{branch} 가지가 아니라서 다음을 부르지 않음"
    if not waited_enough(github, env["GITHUB_RUN_ID"], now):
        return False, (
            f"::warning::대기 타이머가 안 켜져 있어 여기서 멈춤. {env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}"
            f"/settings/environments 에서 {ENVIRONMENT} 을 열고 Wait timer 에 30 을 넣어 저장한 뒤, "
            "Actions 에서 Run workflow 를 누르면 다시 이어짐 (test_area 는 꺼 둘 것)"
        )
    runs = github.call(f"/actions/workflows/{workflow_file(env)}/runs?per_page=100")["workflow_runs"]
    other = newer_run(runs, int(env["GITHUB_RUN_NUMBER"]), branch)
    if other:
        return False, f"더 늦게 시작한 실행 #{other} 이 줄을 이어 가므로 물러남"
    return True, "다음 실행을 부름"


def workflow_file(env) -> str:
    # 예: 소유자/저장소/.github/workflows/metaculus-bot.yml@refs/heads/main
    return env["GITHUB_WORKFLOW_REF"].split("@")[0].rsplit("/", 1)[1]


def run(github, env, now: float) -> str:
    go, why = decide(github, env, now)
    if go:
        # 기본값도 false 지만, 시험장으로 새지 않게 늘 적어서 부름
        body = {"ref": env["GITHUB_REF"].removeprefix("refs/heads/"), "inputs": {"test_area": "false"}}
        github.call(f"/actions/workflows/{workflow_file(env)}/dispatches", body)
    return why


def main() -> int:
    try:
        text, code = run(GitHub(), os.environ, time.time()), 0
    except Exception as error:
        kind = f"HTTP {error.code}" if isinstance(error, urllib.error.HTTPError) else type(error).__name__
        text, code = f"::error::GitHub 에 묻거나 다음 실행을 부르지 못함 ({kind})", 1
    print(text, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text.split("::")[-1] + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
