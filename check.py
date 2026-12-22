"""새 질문이 있는지만 보는 가벼운 확인. 표준 라이브러리만 써서 패키지 설치 없이 몇 초에 끝남.

GITHUB_OUTPUT 에 run=true/false (봇을 돌릴지), save=true/false (상태를 다음 실행까지 남길지)를 적음.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from common import State, load_config, redact, season_warnings, tournaments, usable_models

TYPES = ["binary", "numeric", "multiple_choice", "date", "discrete", "conditional", "group_of_questions"]


def say(text: str) -> None:
    print(redact(text), flush=True)


def finish(run: bool, state: State, save: bool) -> int:
    state.save()
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"run={str(run).lower()}\nsave={str(save).lower()}\n")
    say(f"봇 실행: {'예' if run else '아니오'}")
    return 0


def get_json(url: str, token: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Token {token}", "Accept-Language": "en", "User-Agent": "forecast-bot-check/1.0"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            if error.code < 500 and error.code != 429:
                raise
            last = error
        except (OSError, ValueError) as error:
            last = error
        time.sleep(float(os.getenv("BOT_CHECK_WAIT", "3")) * (attempt + 1))
    raise last


def open_posts(tournament_id, token: str) -> list[dict]:
    base = (os.getenv("METACULUS_API_BASE_URL") or "https://www.metaculus.com/api").rstrip("/")
    posts: list[dict] = []
    for page in range(5):
        # with_cp 를 빼면 내 예측 기록(my_forecasts)이 안 올 수 있어 공식 패키지와 똑같이 보냄. 남의 예측값은 쓰지 않음
        params = {
            "limit": 100, "offset": page * 100, "order_by": "-published_time", "with_cp": "true",
            "include_conditional_cps": "true", "forecast_type": TYPES, "statuses": ["open"],
            "tournaments": [tournament_id],
        }
        data = get_json(f"{base}/posts/?{urllib.parse.urlencode(params, doseq=True)}", token)
        posts += data["results"]
        if len(data["results"]) < 100:
            break
    return posts


def unforecasted_ids(post: dict) -> list:
    """아직 안 낸 질문 번호. 번호는 공식 패키지의 id_of_question 과 같게 맞춤."""

    def done(question: dict) -> bool:
        return bool((question.get("my_forecasts") or {}).get("history"))

    if "group_of_questions" in post:
        return [q["id"] for q in post["group_of_questions"]["questions"] if q.get("status") == "open" and not done(q)]
    if post.get("conditional"):
        c = post["conditional"]
        return [] if done(c["question_yes"]) or done(c["question_no"]) else [{**post, **c}["id"]]
    question = post.get("question")
    if not question or question.get("status") != "open" or done(question):
        return []
    return [question["id"]]


def main() -> int:
    config, state = load_config(), State()
    token = os.getenv("METACULUS_TOKEN")
    if not token:
        say("METACULUS_TOKEN 이 없어서 할 일이 없음. 넣는 법은 README.md 에 있음")
        return finish(False, state, False)
    for warning in season_warnings(config):
        say(f"::warning::{warning}")

    new, problems = [], []
    for tournament in tournaments(config):
        try:
            ids = [i for post in open_posts(tournament["id"], token) for i in unforecasted_ids(post)]
            say(f"{tournament['name']}: 아직 안 낸 질문 {len(ids)}개")
            new += ids
        except urllib.error.HTTPError as error:
            if error.code == 401:
                say("::error::Metaculus 가 토큰을 거절함 (401). METACULUS_TOKEN 을 다시 넣어야 함")
                due = state.alert_due("token", 24)  # 실패 메일은 하루 한 번만
                finish(False, state, due)
                return 1 if due else 0
            problems.append(f"{tournament['name']}: HTTP {error.code}")
        except Exception as error:  # 형식이 바뀌었거나 연결이 안 됨
            problems.append(f"{tournament['name']}: {type(error).__name__}")

    state.data["seen"] = sorted(set(map(str, new)))
    ready = [i for i in new if not state.is_waiting(i)]
    if problems:
        say(f"::warning::확인하지 못한 대회가 있음: {', '.join(problems)}")

    if state.data["comments"]:
        say("지난번에 못 보낸 근거 글이 있음")
        return finish(True, state, True)
    if ready and not usable_models(config, state, "forecast"):
        say("::warning::새 질문은 있지만 지금 쓸 수 있는 모델이 없음 (키 없음, 하루 한도, 거절 중 하나)")
        return finish(False, state, False)
    if ready:
        return finish(True, state, True)
    # 확인이 안 되는 동안 질문을 놓치지 않게, 한 시간에 한 번은 공식 패키지로 직접 확인함
    if problems and state.alert_due("blind_run", 1):
        return finish(True, state, True)
    return finish(False, state, False)


if __name__ == "__main__":
    sys.exit(main())
