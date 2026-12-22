"""설정, 상태 파일, 모델 고르기. 표준 라이브러리만 씀 (check.py 가 패키지 설치 없이 쓰기 때문)."""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
TIERS = ("sponsored", "free", "paid")  # 앞에서부터 씀


def load_config() -> dict:
    return json.loads(Path(os.getenv("BOT_CONFIG") or HERE / "config.json").read_text("utf-8"))


def tournaments(config: dict) -> list[dict]:
    if os.getenv("BOT_TEST_AREA") == "true":
        return [config["test_tournament"]]
    return config["tournaments"]


def season_warnings(config: dict) -> list[str]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return [
        f"{t['name']} 이(가) {t['ends']} 에 끝났음. config.json 의 대회 id 를 새 시즌으로 바꿀 것"
        for t in config["tournaments"]
        if t.get("ends") and today > t["ends"]
    ]


# ---------------------------------------------------------------- 비밀값 가리기

SECRET_WORDS = ("TOKEN", "KEY", "SECRET", "CLIENT_ID")


def redact(text: str) -> str:
    for name, value in os.environ.items():
        if any(word in name.upper() for word in SECRET_WORDS) and len(value) >= 8:
            text = text.replace(value, "***")
    return re.sub(r"\b(user|org)_\w{8,}", "***", text)  # OpenRouter 오류 글에 계정 번호가 섞여 나옴


# ---------------------------------------------------------------- 상태 파일


class State:
    """실행 사이에 이어 쓰는 값. 잃어버려도 겹쳐 내지는 않음 (낸 기록은 서버에서 읽음)."""

    def __init__(self) -> None:
        folder = Path(os.getenv("BOT_STATE_DIR") or HERE / ".bot_state")
        self.path = folder / "state.json"
        self.data: dict = {}
        try:
            loaded = json.loads(self.path.read_text("utf-8"))
            if isinstance(loaded, dict):
                self.data = loaded
        except (OSError, ValueError):
            pass
        if isinstance(self.data.get("capped"), str):  # 옛 상태 파일. OpenRouter 하나만 쓰던 때의 날짜
            self.data["capped"] = {"free": self.data["capped"]}
        for key, empty in (("calls", {}), ("capped", {}), ("retry", {}), ("dead", {}), ("comments", []), ("alerts", {}), ("seen", [])):
            if not isinstance(self.data.get(key), type(empty)):
                self.data[key] = empty
        old = time.time() - 86400
        self.data["retry"] = {k: v for k, v in self.data["retry"].items() if v.get("next", 0) > old}
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.data.get("day") != today:  # 무료 한도가 UTC 자정에 풀림
            self.data["day"] = today
            self.data["calls"] = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.data, ensure_ascii=False), "utf-8")
        temp.replace(self.path)

    # 하루 호출 수. account 는 account_of 가 주는 이름
    def is_capped(self, account: str) -> bool:
        """오늘 하루 한도를 다 썼다고 회사가 알려 왔는지."""
        return self.data["capped"].get(account) == self.data["day"]

    def calls_left(self, config: dict, account: str) -> int:
        if self.is_capped(account):
            return 0
        return max(0, config["max_calls_per_day"].get(account, 0) - self.data["calls"].get(account, 0))

    def add_call(self, account: str) -> None:
        self.data["calls"][account] = self.data["calls"].get(account, 0) + 1

    # 실패한 질문은 10분, 20분, 40분, 60분 뒤에 다시 (포기하지 않음)
    def question_failed(self, question_id) -> None:
        tries = self.data["retry"].get(str(question_id), {}).get("tries", 0) + 1
        wait = min(60, 10 * 2 ** (tries - 1)) * 60
        self.data["retry"][str(question_id)] = {"tries": tries, "next": time.time() + wait}

    def question_done(self, question_id) -> None:
        self.data["retry"].pop(str(question_id), None)

    def is_waiting(self, question_id) -> bool:
        return self.data["retry"].get(str(question_id), {}).get("next", 0) > time.time()

    def alert_due(self, name: str, hours: float) -> bool:
        """같은 알림을 정한 시간에 한 번만."""
        if self.data["alerts"].get(name, 0) + hours * 3600 > time.time():
            return False
        self.data["alerts"][name] = time.time()
        return True


# ---------------------------------------------------------------- 모델 고르기


def tier_of(model: str, config: dict) -> str:
    """이 모델을 부르면 누구 돈이 나가는지. 모르는 것은 전부 paid 로 봄."""
    if model.startswith("openrouter/"):
        if model.endswith(":free") or model == "openrouter/openrouter/free":
            return "free"
        return "sponsored" if os.getenv("OPENROUTER_SPONSORED_KEY") else "paid"
    # groq, gemini 는 카드를 등록하면 같은 이름으로 돈이 나감. 카드가 없다고 확인한 것만 무료로 봄
    if config["no_card_confirmed"].get(model.split("/")[0]) is True:
        return "free"
    return "paid"


def account_of(tier: str, model: str) -> str:
    """하루 호출을 세는 칸. 무료는 회사마다 한도가 따로라 나눠 셈. "free" 칸은 OpenRouter 몫임."""
    provider = model.split("/")[0]
    return provider if tier == "free" and provider != "openrouter" else tier


def key_for(model: str) -> str | None:
    provider = model.split("/")[0]
    if provider == "openrouter":
        if model.endswith(":free") or model == "openrouter/openrouter/free":
            return os.getenv("OPENROUTER_API_KEY") or os.getenv("OPENROUTER_SPONSORED_KEY") or None
        return os.getenv("OPENROUTER_SPONSORED_KEY") or os.getenv("OPENROUTER_API_KEY") or None
    return os.getenv(f"{provider.upper()}_API_KEY") or None


def usable_models(config: dict, state: State, purpose: str) -> list[tuple[str, str]]:
    """지금 부를 수 있는 (구분, 모델) 목록. 지원 -> 무료 -> 유료 순서."""
    found = []
    for tier in TIERS:
        if tier == "paid" and config["allow_paid_models"] is not True:
            continue
        for model in config["models"][tier][purpose]:
            if tier_of(model, config) != tier:  # 엉뚱한 칸에 적힌 유료 모델이 새어 나가지 않게
                continue
            if state.calls_left(config, account_of(tier, model)) <= 0:
                continue
            if key_for(model) and state.data["dead"].get(model, 0) < time.time():
                found.append((tier, model))
    return found
