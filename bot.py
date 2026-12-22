"""Metaculus 예측 봇. 공식 틀(FallTemplateBot2026)을 물려받고 필요한 것만 덧댐.

덧댄 것: 돈 나가는 모델 막기, 모델 갈아타기, 하루 한도, 질문별 오류 넘기기, 못 보낸 근거 글 다시 보내기,
기록에서 비밀값과 예측값 빼기.
"""
from __future__ import annotations

import os

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # 시작할 때 가격표를 내려받지 않게

import ast
import asyncio
import functools
import logging
import re
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone

from common import State, account_of, key_for, load_config, redact, tier_of, tournaments, usable_models

log = logging.getLogger("bot")


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def set_up_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(RedactingFormatter("%(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # 라이브러리 기록에는 질문별 예측값과 근거가 그대로 찍힘. 공개 기록에 남기지 않고,
    # 사람이 열린 질문의 결과를 보고 봇을 고치는 일도 없게 끔
    for name in ("forecasting_tools", "litellm", "LiteLLM", "httpx", "openai", "asyncio", "asknews_sdk"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    # 질문을 못 읽었다는 경고는 남김 (예측값은 안 들어 있음)
    logging.getLogger("forecasting_tools.helpers.metaculus_client").setLevel(logging.WARNING)


set_up_logging()

from forecasting_tools.ai_models import general_llm
from forecasting_tools.ai_models.general_llm import GeneralLlm
from forecasting_tools.data_models.binary_report import BinaryPrediction
from forecasting_tools.data_models.multiple_choice_report import PredictedOption, PredictedOptionList
from forecasting_tools.data_models.numeric_report import DatePercentile, Percentile
from forecasting_tools.data_models.questions import MultipleChoiceQuestion
from forecasting_tools.forecast_bots.official_bots import template_bot_2026_fall as template
from forecasting_tools.helpers.metaculus_client import ApiFilter, MetaculusClient

PERCENTILES = [10, 20, 40, 60, 80, 90]


class PaidModelBlocked(RuntimeError):
    pass


class NoModelLeft(RuntimeError):
    pass


def short(error: BaseException) -> str:
    text = " ".join(str(error).split())
    return redact(f"{type(error).__name__}: {text[:200]}")


def reasons(error: BaseException) -> str:
    """질문 하나가 실패한 까닭. 공식 패키지가 오류를 겹겹이 싸므로 오류 이름만 뽑음 (글에는 예측값이 섞일 수 있음)."""
    names = re.findall(r"\b[A-Z]\w*(?:Error|Exception|Timeout|ModelLeft|ModelBlocked)\b", str(error))
    return ", ".join(dict.fromkeys([type(error).__name__, *names]))[:200]


# ---------------------------------------------------------------- 돈 나가는 모델 막기


def block_paid_calls(config: dict) -> None:
    """모든 모델 호출이 지나가는 마지막 길목에서 한 번 더 막음."""
    if config["allow_paid_models"] is True:
        return
    # 공식 틀은 이 키가 보이면 유료 모델을 기본값으로 고름. 아예 안 보이게 함
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "PERPLEXITY_API_KEY", "EXA_API_KEY"):
        os.environ.pop(name, None)

    def check(kwargs: dict) -> None:
        model = kwargs.get("model", "")
        tier = tier_of(model, config)
        if tier == "free":
            return
        if tier == "sponsored" and kwargs.get("api_key") == os.getenv("OPENROUTER_SPONSORED_KEY"):
            return
        raise PaidModelBlocked(f"돈이 나갈 수 있는 모델이라 막음: {model}")

    def guard(original):
        @functools.wraps(original)
        async def guarded(*args, **kwargs):
            check(kwargs)
            return await original(*args, **kwargs)

        return guarded

    general_llm.acompletion = guard(general_llm.acompletion)
    general_llm.aresponses = guard(general_llm.aresponses)


# ---------------------------------------------------------------- 모델 갈아타기


class Models:
    def __init__(self, config: dict, state: State) -> None:
        self.config, self.state = config, state
        self.llms: dict[str, GeneralLlm] = {}
        self.pace = asyncio.Lock()
        self.last_call: dict[str, float] = {}  # 회사마다 따로
        self.told: set = set()

    def tier(self) -> str | None:
        """지금 예측에 쓰게 될 구분 (sponsored, free, paid)."""
        usable = usable_models(self.config, self.state, "forecast")
        return usable[0][0] if usable else None

    def llm(self, model: str) -> GeneralLlm:
        if model not in self.llms:
            self.llms[model] = GeneralLlm(
                model=model,
                allowed_tries=1,
                temperature=None if "gpt-" in model else 0.3,
                timeout=self.config["model_timeout_seconds"],
                api_key=key_for(model),
            )
        return self.llms[model]

    async def knock(self) -> None:
        """지원 모델이 되는지 질문을 풀기 전에 한 번 물어보고, 안 되면 지원 모델을 한 시간 동안 다 뺌.

        지원금이 떨어졌는데 있는 줄 알면 무료 한도를 지원 받을 때처럼 많이 써 버림.
        """
        dead = self.state.data["dead"]
        for tier, model in usable_models(self.config, self.state, "forecast"):
            if tier != "sponsored":
                return
            self.state.add_call(account_of(tier, model))
            try:
                await self.llm(model).invoke("Reply with the single word OK.")
                return
            except Exception as error:
                self.note_failure(tier, model, error)
                for name in sum(self.config["models"][tier].values(), []):
                    dead[name] = max(dead.get(name, 0), time.time() + 3600)
                return

    async def ask(self, purpose: str, prompt) -> str:
        errors = []
        for attempt in range(2):
            for tier, model in usable_models(self.config, self.state, purpose):
                if len(errors) >= 4:  # 다 같이 고장 난 날에 하루 한도를 태우지 않게
                    break
                account, gaps = account_of(tier, model), self.config["seconds_between_calls"]
                async with self.pace:
                    if self.state.calls_left(self.config, account) <= 0:
                        continue
                    if self.state.data["dead"].get(model, 0) > time.time():
                        continue
                    self.state.add_call(account)  # 실패한 호출도 한도에서 빠지므로 먼저 셈
                    gap = gaps.get(account, gaps[tier])
                    await asyncio.sleep(max(0, self.last_call.get(account, 0) + gap - time.time()))
                    self.last_call[account] = time.time()
                try:
                    return await self.llm(model).invoke(self.fit(account, prompt))
                except Exception as error:
                    errors.append(f"{model} {short(error)}")
                    self.note_failure(tier, model, error)
            if attempt == 0 and usable_models(self.config, self.state, purpose):
                await asyncio.sleep(self.config["model_retry_wait_seconds"])
        raise NoModelLeft(f"{purpose} 에 쓸 모델이 없음. {errors[-3:]}")

    def fit(self, account: str, prompt):
        """1분 토큰 한도가 작은 회사에는 뉴스를 뒤에서 잘라 보냄. 한도보다 긴 글은 통째로 거절당함."""
        limit = self.config.get("max_prompt_chars", {}).get(account)
        if not limit or not isinstance(prompt, str) or len(prompt) <= limit:
            return prompt
        news = re.search(r"Your research assistant says:\n(.*\S)\s*\n\s*Today is \d{4}-\d\d-\d\d\.", prompt, re.S)
        if not news:
            return prompt
        keep = max(0, len(news.group(1)) - (len(prompt) - limit))
        return prompt[:news.start(1) + keep] + prompt[news.end(1):]

    def note_failure(self, tier: str, model: str, error: Exception) -> None:
        status = getattr(error, "status_code", None)
        text = str(error).lower()
        refused = isinstance(error, PaidModelBlocked) or status in (401, 402, 403, 404) or "not a valid model" in text
        if refused:
            self.state.data["dead"][model] = time.time() + self.config["dead_model_hours"] * 3600
        elif status == 429 and re.search(r"per[- ]day|daily", text):
            if tier == "free":  # 한도가 계정 하나로 묶여 있음. 그 회사만 내일까지 쉼
                self.state.data["capped"][account_of(tier, model)] = self.state.data["day"]
            else:
                self.state.data["dead"][model] = self.next_utc_day()
        if (model, status) not in self.told:  # 같은 까닭은 한 실행에 한 번만 적음
            self.told.add((model, status))
            rest = f", {self.config['dead_model_hours']}시간 동안 안 씀" if refused else ""
            log.info(f"  {model} 실패{rest}: {short(error)}")

    def calls_left(self, tier: str) -> int:
        """지금 쓸 수 있는 회사들의 남은 횟수를 합친 것."""
        accounts = {account_of(t, m) for t, m in usable_models(self.config, self.state, "forecast") if t == tier}
        return sum(self.state.calls_left(self.config, account) for account in accounts)

    def capped(self) -> bool:
        """오늘 무료 한도를 다 썼는지. 열쇠를 거절한 회사는 빼고 봄 (다 거절했으면 한도 탓이 아님)."""
        accounts = set()
        for model in self.config["models"]["free"]["forecast"]:
            account = account_of("free", model)
            if tier_of(model, self.config) != "free" or not key_for(model):
                continue
            if self.state.data["dead"].get(model, 0) < time.time() and self.config["max_calls_per_day"].get(account, 0):
                accounts.add(account)
        return bool(accounts) and not any(self.state.calls_left(self.config, account) for account in accounts)

    @staticmethod
    def next_utc_day() -> float:
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        return tomorrow.replace(hour=0, minute=1, second=0).timestamp()


class ChainLlm(GeneralLlm):
    """공식 틀에는 모델 하나처럼 보이고, 안에서는 되는 모델을 차례로 부름."""

    def __init__(self, purpose: str, models: Models) -> None:
        super().__init__(model=f"chain/{purpose}", allowed_tries=1)
        self.purpose, self.models = purpose, models

    async def invoke(self, prompt, system_prompt=None) -> str:
        return await self.models.ask(self.purpose, prompt)


# ---------------------------------------------------------------- 답 읽기 (무료일 때 호출 아끼기)


def parse_locally(text: str, output_type, instructions: str):
    """정해진 마지막 줄 형식이면 모델을 한 번 더 부르지 않고 읽음. 조금이라도 다르면 None."""
    text = text.replace("*", "").replace("`", "")
    try:
        if output_type is BinaryPrediction:
            found = re.findall(r"^\s*Probability:\s*(\d+(?:\.\d+)?)\s*%\s*$", text, re.M | re.I)
            return BinaryPrediction(prediction_in_decimal=float(found[-1]) / 100) if found else None

        if output_type is PredictedOptionList:
            options = ast.literal_eval(re.search(r"^\s*(\[.*\])\s*$", instructions, re.M).group(1))
            values = []
            for option in options:
                found = re.findall(rf"^\s*{re.escape(option)}\s*:\s*(\d+(?:\.\d+)?)\s*%\s*$", text, re.M | re.I)
                values.append(float(found[-1]) / 100)
            if not 0.97 <= sum(values) <= 1.03:
                return None
            return PredictedOptionList(
                predicted_options=[
                    PredictedOption(option_name=o, probability=v / sum(values)) for o, v in zip(options, values)
                ]
            )

        is_date = output_type == list[DatePercentile]
        value = r"(\d{4}-\d\d-\d\d(?:T\d\d:\d\d:\d\dZ)?)" if is_date else r"(-?\d[\d,]*(?:\.\d+)?)"
        found = re.findall(rf"^\s*Percentile\s+(\d+)\s*:\s*{value}\s*$", text, re.M | re.I)[-6:]
        if [int(p) for p, _ in found] != PERCENTILES:
            return None
        if is_date:
            result = [DatePercentile(percentile=int(p) / 100, value=as_utc(v)) for p, v in found]
        else:
            result = [Percentile(percentile=int(p) / 100, value=float(v.replace(",", ""))) for p, v in found]
        values = [r.value for r in result]
        return result if values == sorted(values) else None
    except (AttributeError, IndexError, ValueError, SyntaxError, ZeroDivisionError):
        return None


def as_utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00") if "T" in text else f"{text}T00:00:00+00:00")


def save_parse_calls(models: Models) -> None:
    official = template.structure_output

    async def structure_output(text_to_structure, output_type, *args, additional_instructions="", **kwargs):
        if models.tier() != "sponsored":  # 지원이 있으면 공식 방식(모델이 두 번 읽고 대조)을 그대로 씀
            parsed = parse_locally(text_to_structure, output_type, additional_instructions)
            if parsed is not None:
                return parsed
        return await official(
            text_to_structure, output_type, *args, additional_instructions=additional_instructions, **kwargs
        )

    template.structure_output = structure_output


# ---------------------------------------------------------------- Metaculus 접속과 봇


class Client(MetaculusClient):
    """근거 글은 반드시 남겨야 함. 예측만 가고 글이 실패하면 적어 뒀다가 다음 실행에서 보냄."""

    def __init__(self, state: State, **kwargs) -> None:
        super().__init__(**kwargs)
        self.state = state

    def post_question_comment(self, post_id, comment_text, is_private=True, included_forecast=True) -> None:
        comment_text = redact(comment_text)
        try:
            super().post_question_comment(post_id, comment_text, is_private, included_forecast)
        except Exception as error:
            log.info(f"::warning::근거 글을 못 보냄. 다음 실행에서 다시 보냄 (글 {post_id}): {short(error)}")
            self.state.data["comments"].append({"post_id": post_id, "text": comment_text})

    def resend_comments(self) -> None:
        waiting, self.state.data["comments"] = self.state.data["comments"], []
        for comment in waiting:
            self.post_question_comment(comment["post_id"], comment["text"])

    async def open_questions(self, tournament_id) -> list:
        def api_filter() -> ApiFilter:
            return ApiFilter(
                allowed_tournaments=[tournament_id],
                allowed_statuses=["open"],
                group_question_mode="unpack_subquestions",
            )

        try:
            return await self.get_questions_matching_filter(
                api_filter(), num_questions=500, error_if_question_target_missed=False
            )
        except ValueError:  # 여러 쪽을 읽는 사이 질문이 밀려 겹친 경우. 첫 쪽만 다시 읽음
            return await self.get_questions_matching_filter(api_filter())


class Bot(template.FallTemplateBot2026):
    def __init__(self, models: Models, client: Client) -> None:
        self.models = models
        if os.getenv("ASKNEWS_API_KEY") or (os.getenv("ASKNEWS_CLIENT_ID") and os.getenv("ASKNEWS_SECRET")):
            researcher = "asknews/news-summaries"
        elif usable_models(models.config, models.state, "research"):
            researcher = ChainLlm("research", models)
        else:
            researcher = "no_research"
        super().__init__(
            research_reports_per_question=1,
            predictions_per_research_report=1,  # 질문마다 다시 정함
            publish_reports_to_metaculus=True,
            skip_previously_forecasted_questions=True,
            enable_summarize_research=False,
            extra_metadata_in_explanation=True,
            required_successful_predictions=0,  # 하나라도 성공하면 냄. 안 내면 점수가 없음
            metaculus_client=client,
            llms={
                "default": ChainLlm("forecast", models),
                "parser": ChainLlm("parse", models),
                "summarizer": ChainLlm("parse", models),
                "researcher": researcher,
            },
        )

    async def run_research(self, question) -> str:
        nothing_left = isinstance(self._llms["researcher"], ChainLlm) and not usable_models(
            self.models.config, self.models.state, "research"
        )
        try:
            research = "" if nothing_left else await super().run_research(question)
        except Exception as error:
            log.info(f"  뉴스 찾기 실패. 뉴스 없이 계속함: {short(error)}")
            research = ""
        return research or "No news search was available. Rely on the question text and base rates."

    async def _aggregate_predictions(self, predictions, question):
        # 공식 틀은 고르기 질문만 평균을 씀. 다른 종류처럼 가운데값을 쓰고 합이 1이 되게 맞춤
        if not isinstance(question, MultipleChoiceQuestion):
            return await super()._aggregate_predictions(predictions, question)
        valid = [p.to_dict() for p in predictions if set(p.to_dict()) == set(question.options)]
        if not valid:
            raise ValueError("고르기 답의 이름이 질문의 보기와 다름")
        medians = [statistics.median(p[option] for p in valid) for option in question.options]
        return PredictedOptionList(
            predicted_options=[
                PredictedOption(option_name=o, probability=m / sum(medians)) for o, m in zip(question.options, medians)
            ]
        )

    def make_llm_dict(self) -> dict:
        names = {p: [m for _, m in usable_models(self.models.config, self.models.state, p)] for p in ("forecast", "parse")}
        researcher = self._llms["researcher"]
        return {**names, "research": researcher if isinstance(researcher, str) else "model search"}


def predictions_for(models: Models, tier: str, waiting: int) -> int:
    """질문 하나에 몇 번 물을지. 한도가 모자라면 횟수를 줄여 더 많은 질문에 냄."""
    wanted = models.config["predictions_per_question"][tier]
    calls_each = 3 if tier == "sponsored" else 1
    left = models.calls_left(tier)
    return max(1, min(wanted, left // (waiting * calls_each)))


async def run() -> int:
    config, state = load_config(), State()
    if not os.getenv("METACULUS_TOKEN"):
        log.info("METACULUS_TOKEN 이 없어서 할 일이 없음")
        return 0
    block_paid_calls(config)
    models = Models(config, state)
    save_parse_calls(models)
    client = Client(state, sleep_seconds_between_requests=config["metaculus_seconds_between_requests"],
                    sleep_jitter_seconds=min(1, config["metaculus_seconds_between_requests"]))
    try:
        return await forecast_everything(config, state, models, client)
    finally:
        state.save()


async def forecast_everything(config: dict, state: State, models: Models, client: Client) -> int:
    started = time.time()
    client.resend_comments()

    questions, seen_ids, unread = {}, set(state.data["seen"]), 0
    for tournament in tournaments(config):
        try:
            for question in await client.open_questions(tournament["id"]):
                questions[question.id_of_question] = question
        except Exception as error:
            unread += 1
            log.info(f"::warning::{tournament['name']} 을(를) 못 읽음. 나머지는 계속함: {short(error)}")

    soon = datetime.now(timezone.utc) + timedelta(minutes=1)
    todo = [
        q for q in questions.values()
        if not q.already_forecasted and not state.is_waiting(q.id_of_question) and not (q.close_time and q.close_time < soon)
    ]
    todo.sort(key=lambda q: q.close_time or datetime.max.replace(tzinfo=timezone.utc))  # 먼저 닫히는 것부터
    log.info(f"열린 질문 {len(questions)}개, 이번에 낼 질문 {len(todo)}개")

    # 가벼운 확인에는 보였는데 공식 패키지가 못 읽은 질문. 매번 설치만 되풀이하지 않게 미룸
    if not unread:
        for question_id in seen_ids - {str(i) for i in questions}:
            log.info(f"::warning::공식 패키지가 읽지 못한 질문 {question_id}")
            state.question_failed(question_id)

    if todo:
        await models.knock()
    bot = Bot(models, client)
    done = failed = 0
    for index, question in enumerate(todo):
        if time.time() - started > config["max_run_minutes"] * 60:
            log.info("정한 시간이 다 됨. 남은 질문은 다음 실행에서 이어 감")
            break
        tier = models.tier()
        if tier is None:
            log.info(f"::warning::쓸 수 있는 모델이 없어 질문 {len(todo) - index}개를 못 냄")
            break
        times = predictions_for(models, tier, len(todo) - index)
        bot.predictions_per_research_report = times
        bot._structure_output_validation_samples = 2 if tier == "sponsored" else 1
        label = f"{question.get_api_type_name()} 질문 {question.id_of_question}"
        result = (await bot.forecast_questions([question], return_exceptions=True))[0]
        if isinstance(result, BaseException):
            failed += 1
            state.question_failed(question.id_of_question)
            log.info(f"  실패: {label}. 나머지는 계속함: {reasons(result)}")
        else:
            done += 1
            state.question_done(question.id_of_question)
            log.info(f"  냄: {label} ({times}번 물음)")
        state.save()  # 도중에 끊겨도 센 것이 남게
    log.info(f"끝. 낸 질문 {done}개, 실패 {failed}개, 오늘 모델 호출 {state.data['calls']}")
    if todo and models.tier() is None and not models.capped() and state.alert_due("no_model", 24):
        log.info("::error::모델이 열쇠를 다 거절함. OPENROUTER_API_KEY 를 새로 만들어 넣어야 함")
        return 1  # 실패 메일은 하루 한 번만. 한도를 다 쓴 날은 내일 저절로 풀리니 알리지 않음
    return 0


def main() -> int:
    try:
        return asyncio.run(run())
    except Exception as error:
        log.info(f"::error::{short(error)}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
