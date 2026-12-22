"""실패를 하루 한 번만 실패로 알림. 30분마다 도니 같은 고장으로 메일이 하루 48통 가지 않게 함.

BOT_OUTCOMES 에 앞 단계들의 결과를 받아 GITHUB_OUTPUT 에 fail=true/false 를 적음.
"""
from __future__ import annotations

import os

from common import State


def main() -> None:
    fail = False
    if "failure" in os.environ["BOT_OUTCOMES"].split():
        state = State()
        # 24시간으로 하면 check.py, bot.py 가 하루 한 번 내는 실패가 몇 초 차이로 묻힐 수 있음
        fail = state.alert_due("run_failed", 23)
        state.save()
        print("이번 실행을 실패로 알림" if fail else "::warning::실패한 단계가 있음. 하루 안에 이미 알려서 메일은 안 보냄")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
        f.write(f"fail={str(fail).lower()}\n")


if __name__ == "__main__":
    main()
