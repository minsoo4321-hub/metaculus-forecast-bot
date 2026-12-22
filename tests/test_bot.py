"""자동 시험. python -m unittest discover -s tests

진짜 Metaculus 나 진짜 모델은 부르지 않음. 전부 흉내 낸 서버(fake_server.py)가 상대임.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import unittest
from unittest import mock

from helpers import FREE_KEY, GROQ_KEY, ROOT, SPONSORED_KEY, Rig
from fake_server import BOT_TOKEN, default_posts, iso, post, question

import bot
import common
from common import State, load_config, tier_of, usable_models


# 진짜 설정에서 groq 를 켜도 '확인 전'의 시험이 그대로 남게, 설정 파일에 기대지 않고 적음
NOT_CONFIRMED = {"no_card_confirmed": {"groq": False, "gemini": False}}


def many_binary(count: int) -> list[dict]:
    return [post(200 + i, "minibench", {"question": question(2000 + i, "binary", f"BINARY 예시 {i}번")}) for i in range(count)]


class 처음부터끝까지(unittest.TestCase):
    def test_종류별로_맞는_형식이_가고_두번_돌려도_안_겹침(self):
        with Rig() as rig:
            self.assertEqual(rig.check()["run"], "true")
            first = rig.bot()
            self.assertEqual(first["code"], 0, first["text"])
            sent = {f["question"]: f for f in rig.server.forecasts}
            self.assertEqual(set(sent), {1001, 1002, 1003, 1004, 1005}, first["text"])
            self.assertEqual(rig.server.rejected, [])
            self.assertEqual(sent[1001]["probability_yes"], 0.35)
            self.assertEqual({k: round(v, 3) for k, v in sent[1002]["probability_yes_per_category"].items()},
                             {"Red": 0.6, "Blue": 0.3, "Green": 0.1})
            self.assertEqual([len(sent[i]["continuous_cdf"]) for i in (1003, 1004, 1005)], [201, 201, 12])
            # 모델이 말한 10%~90% 자리에 실제로 그 확률이 놓였는지 (숫자: 20 이하 40%, 32 이하 80%)
            self.assertAlmostEqual(sent[1003]["continuous_cdf"][40], 0.4, delta=0.03)
            self.assertAlmostEqual(sent[1003]["continuous_cdf"][64], 0.8, delta=0.04)
            # 날짜: 2027-01-25 는 100일 중 24일째, 40%
            self.assertAlmostEqual(sent[1004]["continuous_cdf"][48], 0.4, delta=0.03)

            self.assertEqual(sorted(c["on_post"] for c in rig.server.comments), [101, 102, 103, 104, 105])
            for comment in rig.server.comments:
                self.assertTrue(comment["is_private"] and comment["included_forecast"])
                self.assertIn("Reasoning for the example question", comment["text"])

            self.assertEqual(rig.check()["run"], "false")  # 새 질문이 없으면 봇을 안 돌림
            rig.bot()  # 그래도 돌렸다면
            self.assertEqual(len(rig.server.forecasts), 5)
            self.assertEqual(len(rig.server.comments), 5)

    def test_두_대회에_같은_질문이_있어도_한_번만(self):
        same = question(1001, "binary", "BINARY 같은 질문")
        with Rig([post(101, "minibench", {"question": same}), post(101, "33121", {"question": same})]) as rig:
            rig.bot()
            self.assertEqual(len(rig.server.forecasts), 1)

    def test_질문_하나가_고장_나도_나머지는_계속하고_나중에_다시_함(self):
        with Rig() as rig:
            rig.server.broken_titles = ("CHOICE 예시",)
            rig.check()
            done = rig.bot()
            self.assertEqual(done["code"], 0)
            self.assertEqual({f["question"] for f in rig.server.forecasts}, {1001, 1003, 1004, 1005})
            self.assertIn("실패: multiple_choice 질문 1002", done["text"])
            self.assertEqual(rig.check()["run"], "false")  # 바로 되풀이하지 않고 10분 쉼
            rig.server.broken_titles = ()
            rig.edit_state(retry={"1002": {"tries": 1, "next": time.time() - 1}})
            self.assertEqual(rig.check()["run"], "true")
            rig.bot()
            self.assertEqual(rig.server.forecasts[-1]["question"], 1002)
            self.assertNotIn("1002", rig.state()["retry"])

    def test_근거_글만_실패하면_다음_실행에서_보냄(self):
        with Rig(many_binary(1)) as rig:
            rig.server.fail_comments = 1
            rig.check()
            rig.bot()
            self.assertEqual((len(rig.server.forecasts), len(rig.server.comments)), (1, 0))
            self.assertEqual(rig.check()["run"], "true")
            rig.bot()
            self.assertEqual((len(rig.server.forecasts), len(rig.server.comments)), (1, 1))
            self.assertEqual(rig.check()["run"], "false")

    def test_묶음_질문은_하나하나_냄(self):
        parts = [question(3001, "binary", "BINARY 묶음", label="A"), question(3002, "binary", "BINARY 묶음", label="B")]
        group = {"group_of_questions": {"fine_print": "", "description": "", "resolution_criteria": "", "questions": parts}}
        with Rig([post(300, "minibench", group)]) as rig:
            self.assertEqual(rig.check()["run"], "true")
            rig.bot()
            self.assertEqual({f["question"] for f in rig.server.forecasts}, {3001, 3002})
            self.assertEqual(rig.check()["run"], "false")

    def test_공식_패키지가_못_읽는_질문_때문에_계속_돌지_않음(self):
        broken = question(1002, "multiple_choice", "CHOICE 보기가 빠진 질문")
        with Rig([post(102, "minibench", {"question": broken})]) as rig:
            self.assertEqual(rig.check()["run"], "true")
            self.assertIn("읽지 못한 질문 1002", rig.bot()["text"])
            self.assertEqual(rig.check()["run"], "false")


class 값_고르기(unittest.TestCase):
    def test_여러_번_물어_가운데값을_씀(self):
        with Rig(many_binary(1)) as rig:
            rig.server.binary_answers = [90, 20, 30]
            rig.bot()
            self.assertEqual(rig.server.forecasts[0]["probability_yes"], 0.3)  # 평균이면 0.467

    def test_고르기_질문도_평균이_아니라_가운데값(self):
        with Rig() as rig, mock.patch.dict(os.environ, {"BOT_STATE_DIR": "/nonexistent", "METACULUS_TOKEN": BOT_TOKEN}):
            choice = next(p for p in rig.server.posts if p["id"] == 102)
            asked = bot.MultipleChoiceQuestion.from_metaculus_api_json(choice)
            state = State()
            robot = bot.Bot(bot.Models(load_config(), state), bot.Client(state))
            answers = [
                bot.PredictedOptionList(predicted_options=[
                    bot.PredictedOption(option_name=n, probability=p) for n, p in zip(asked.options, row)])
                for row in ([0.6, 0.3, 0.1], [0.6, 0.3, 0.1], [0.1, 0.1, 0.8])
            ]
            result = asyncio.run(robot._aggregate_predictions(answers, asked)).to_dict()
            self.assertEqual({k: round(v, 3) for k, v in result.items()}, {"Red": 0.6, "Blue": 0.3, "Green": 0.1})

    def test_형식을_안_지킨_답은_정리_담당_모델이_읽음(self):
        with Rig() as rig:
            rig.server.sloppy = True
            text = rig.bot()["text"]
            self.assertEqual(len(rig.server.forecasts), 5, text)
            self.assertTrue(any("convert the text" in c["prompt"] for c in rig.server.llm_calls))

    def test_지원을_받으면_지원_열쇠로_공식_방식대로(self):
        with Rig(OPENROUTER_SPONSORED_KEY=SPONSORED_KEY) as rig:
            text = rig.bot()["text"]
            self.assertEqual(len(rig.server.forecasts), 5, text)
            used = {(c["model"], c["auth"]) for c in rig.server.llm_calls if c["path"].startswith("/openrouter")}
            self.assertEqual(used, {(name, f"Bearer {SPONSORED_KEY}") for name in (
                "anthropic/claude-opus-5.5", "anthropic/claude-haiku-5.5", "perplexity/sonar-pro")})

    def test_지원금이_떨어지면_한_번만_확인하고_무료답게_아껴_씀(self):
        for status in (402, 500):
            with self.subTest(status=status), Rig(OPENROUTER_SPONSORED_KEY=SPONSORED_KEY) as rig:
                rig.server.key_status = {"sponsored": status}
                text = rig.bot()["text"]
                self.assertEqual(len(rig.server.forecasts), 5, text)
                self.assertEqual(text.count("(3번 물음)"), 5, text)
                self.assertEqual(rig.state()["calls"], {"sponsored": 1, "free": 15})

    def test_남의_예측값을_모델에게_안_넘김(self):
        with Rig() as rig:
            rig.bot()
            self.assertTrue(rig.server.llm_calls)
            self.assertFalse(any("77123" in c["prompt"] for c in rig.server.llm_calls))
            self.assertFalse(any("77123" in c["text"] for c in rig.server.comments))

    def test_답_읽기는_형식이_조금만_달라도_안_읽음(self):
        read, options = bot.parse_locally, "Make sure:\n['Red', 'Blue: dark']\n"
        self.assertEqual(read("**Probability: 7%**", bot.BinaryPrediction, "").prediction_in_decimal, 0.07)
        self.assertIsNone(read("Probability: about 7%", bot.BinaryPrediction, ""))
        good = read("Red: 70%\nBlue: dark: 30%", bot.PredictedOptionList, options)
        self.assertAlmostEqual(good.to_dict()["Blue: dark"], 0.3)
        self.assertIsNone(read("Red: 70%", bot.PredictedOptionList, options))
        self.assertIsNone(read("Red: 70%\nBlue: dark: 80%", bot.PredictedOptionList, options))
        lines = lambda values: "\n".join(f"Percentile {p}: {v}" for p, v in zip(bot.PERCENTILES, values))
        numbers = list[bot.Percentile]
        self.assertEqual(read(lines(["1", "2", "3", "4", "5", "1,000"]), numbers, "")[-1].value, 1000)
        self.assertIsNone(read(lines(["1", "2", "3", "4", "5", "6 million"]), numbers, ""))
        self.assertIsNone(read(lines([6, 5, 4, 3, 2, 1]), numbers, ""))


class 돈(unittest.TestCase):
    def test_유료_열쇠가_있어도_안_부름(self):
        """돈 나가는 열쇠를 다 넣어 두고, 무료 모델이 전부 고장 나도 유료로 안 넘어감."""
        with Rig(many_binary(1), NOT_CONFIRMED, OPENAI_API_KEY="fake-openai-key-222", ANTHROPIC_API_KEY="fake-anthropic-333",
                 GROQ_API_KEY="fake-groq-key-444", GEMINI_API_KEY="fake-gemini-key-555") as rig:
            rig.server.broken_titles = ("BINARY",)
            rig.bot()
            called = {c["model"] for c in rig.server.llm_calls if c["path"].startswith("/openrouter")}
            self.assertTrue(called)
            self.assertTrue(all(m.endswith(":free") or m == "openrouter/free" for m in called), called)
            self.assertEqual(rig.server.forecasts, [])

    def test_마지막_길목에서도_막음(self):
        config = {**load_config(), **NOT_CONFIRMED}
        nowhere = "http://127.0.0.1:9/v1"  # 막기가 고장 나도 진짜 서버로는 안 나가게
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": FREE_KEY}):
            for name in ("acompletion", "aresponses"):
                original = getattr(bot.general_llm, name)
                self.addCleanup(setattr, bot.general_llm, name, original)
            bot.block_paid_calls(config)
            for model in ("openrouter/anthropic/claude-opus-5.5", "openai/gpt-6-sol", "gemini/gemini-3.8-flash",
                          "groq/openai/gpt-oss-120b"):
                with self.assertRaises(bot.PaidModelBlocked):
                    asyncio.run(bot.GeneralLlm(model=model, allowed_tries=1, api_key="x", base_url=nowhere).invoke("hi"))

    def test_모델_구분(self):
        config = {**load_config(), "no_card_confirmed": {"groq": False, "gemini": False}}
        self.assertIs(config["allow_paid_models"], False)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(tier_of("openrouter/openai/gpt-oss-120b:free", config), "free")
            self.assertEqual(tier_of("openrouter/openai/gpt-oss-120b", config), "paid")
            self.assertEqual(tier_of("groq/openai/gpt-oss-120b", config), "paid")
            config["no_card_confirmed"]["groq"] = True
            self.assertEqual(tier_of("groq/openai/gpt-oss-120b", config), "free")
        # 유료 모델을 무료 칸에 잘못 적어도 안 뽑힘
        config["models"]["free"]["forecast"] = ["openrouter/anthropic/claude-opus-5.5"]
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": FREE_KEY, "BOT_STATE_DIR": "/nonexistent"}, clear=True):
            self.assertEqual(usable_models(config, State(), "forecast"), [])

    def test_하루_한도를_안_넘고_모자라면_횟수를_줄여_더_많이_냄(self):
        limits = {"sponsored": 0, "free": 7, "paid": 0}
        with Rig(many_binary(9), {"max_calls_per_day": limits}) as rig:
            done = rig.bot()
            text = done["text"]
            self.assertEqual(done["code"], 0, text)  # 내일 저절로 풀리는 일이라 실패 메일을 안 보냄
            self.assertEqual(len(rig.server.llm_calls), 7)
            self.assertEqual(len(rig.server.forecasts), 7, text)  # 한 번씩만 물어 7개
            self.assertIn("질문 2개를 못 냄", text)
            self.assertEqual(rig.check()["run"], "false")  # 오늘은 더 못 하니 설치도 안 함
            rig.edit_state(day="2000-01-01")
            self.assertEqual(rig.check()["run"], "true")  # 날이 바뀌면 다시


    def test_열쇠가_거절당하면_하루_한_번만_실패로_알리고_한도를_다_쓴_날은_안_알림(self):
        for status, codes in ((401, [1, 0]), (429, [0, 0])):
            with self.subTest(status=status), Rig(many_binary(1)) as rig:
                rig.server.key_status = {"free": status}
                got = []
                for _ in codes:
                    done = rig.bot()
                    got.append(done["code"])
                    rig.edit_state(dead={}, retry={}, capped="")  # 몇 시간 뒤
                self.assertEqual(got, codes, rig.log)
                self.assertEqual(rig.log.count("::error::"), sum(codes))


class 회사별_한도(unittest.TestCase):
    """groq 는 카드가 없다고 확인한 뒤(no_card_confirmed)의 모습을 흉내 냄. 진짜 설정은 false 임."""

    CONFIRMED = {"no_card_confirmed": {"groq": True, "gemini": False}}

    @staticmethod
    def calls(rig, company: str) -> int:
        return sum(c["path"].startswith(f"/{company}/") for c in rig.server.llm_calls)

    def limits(self, free: int, groq: int) -> dict:
        return {**self.CONFIRMED, "max_calls_per_day": {"sponsored": 0, "free": free, "groq": groq, "paid": 0}}

    def test_openrouter_한도가_끝나면_groq_로_이어_감(self):
        with Rig(many_binary(9), self.limits(4, 3), GROQ_API_KEY=GROQ_KEY) as rig:
            text = rig.bot()["text"]
            self.assertEqual((self.calls(rig, "openrouter"), self.calls(rig, "groq")), (4, 3), text)
            self.assertEqual(len(rig.server.forecasts), 7, text)
            self.assertEqual(rig.state()["calls"], {"free": 4, "groq": 3})
            self.assertEqual({(c["model"], c["auth"]) for c in rig.server.llm_calls if c["path"].startswith("/groq/")},
                             {("openai/gpt-oss-120b", f"Bearer {GROQ_KEY}")})
            self.assertEqual(rig.check()["run"], "false")  # 두 회사 다 끝나면 내일까지 쉼

    def test_몇_번_물을지는_남은_횟수를_합쳐_정함(self):
        with Rig(many_binary(2), self.limits(4, 2), GROQ_API_KEY=GROQ_KEY) as rig:
            text = rig.bot()["text"]
            self.assertEqual(text.count("(3번 물음)"), 2, text)  # openrouter 만 세면 2번씩임
            self.assertEqual(rig.state()["calls"], {"free": 4, "groq": 2})

    def test_groq_가_하루_한도를_알려도_openrouter_는_계속됨(self):
        groq_first = load_config()["models"]
        groq_first["free"]["forecast"].insert(0, "groq/openai/gpt-oss-120b")
        with Rig(many_binary(3), {**self.limits(45, 30), "models": groq_first}, GROQ_API_KEY=GROQ_KEY) as rig:
            rig.server.key_status = {"groq": 429}
            done = rig.bot()
            self.assertEqual((done["code"], len(rig.server.forecasts)), (0, 3), done["text"])
            state = rig.state()
            self.assertEqual(list(state["capped"]), ["groq"])
            self.assertEqual(state["calls"]["free"], 9)
            before = self.calls(rig, "groq")
            self.assertLessEqual(before, 3)  # 첫 질문에서 한꺼번에 나간 것뿐
            rig.server.posts += [post(900, "minibench", {"question": question(9000, "binary", "BINARY 새 질문")})]
            self.assertEqual(rig.check()["run"], "true")
            rig.bot()
            self.assertEqual((len(rig.server.forecasts), self.calls(rig, "groq")), (4, before))

    def test_openrouter_가_하루_한도를_알려도_groq_는_계속됨(self):
        with Rig(many_binary(2), self.limits(45, 30), GROQ_API_KEY=GROQ_KEY) as rig:
            rig.server.key_status = {"free": 429}
            done = rig.bot()
            self.assertEqual((done["code"], len(rig.server.forecasts)), (0, 2), done["text"])
            self.assertEqual(list(rig.state()["capped"]), ["free"])
            self.assertEqual(self.calls(rig, "groq"), 6)

    def test_카드가_없다고_확인하기_전에는_groq_를_안_부름(self):
        for status in ({}, {"free": 429}):  # openrouter 가 막혀도 넘어가지 않음
            with self.subTest(status=status), Rig(many_binary(2), NOT_CONFIRMED, GROQ_API_KEY=GROQ_KEY) as rig:
                rig.server.key_status = status
                rig.bot()
                self.assertGreater(self.calls(rig, "openrouter"), 0)
                self.assertEqual(self.calls(rig, "groq"), 0)
                self.assertNotIn("groq", rig.state()["calls"])

    def test_옛_상태_파일을_읽어도_openrouter_를_45번_넘게_안_부름(self):
        self.assertEqual(load_config()["max_calls_per_day"]["free"], 45)
        for groq, sent in ((False, 5), (True, 9)):
            with self.subTest(groq=groq), Rig(many_binary(9), self.CONFIRMED if groq else NOT_CONFIRMED,
                                              GROQ_API_KEY=GROQ_KEY) as rig:
                rig.check()
                old = {k: rig.state()[k] for k in ("day", "retry", "dead", "comments", "alerts", "seen")}
                rig.state_path.write_text(json.dumps({**old, "calls": {"free": 40}, "capped": "2026-12-21"}), "utf-8")
                done = rig.bot()
                self.assertEqual((done["code"], len(rig.server.forecasts)), (0, sent), done["text"])
                self.assertEqual(self.calls(rig, "openrouter"), 5)
                self.assertEqual(rig.state()["calls"]["free"], 45)

    def test_옛_상태_파일의_오늘_한도_표시를_알아들음(self):
        with Rig(many_binary(1)) as rig:
            rig.check()
            rig.edit_state(capped=rig.state()["day"], calls={"free": 20})
            self.assertEqual(rig.check()["run"], "false")
            self.assertEqual(rig.state()["capped"], {"free": rig.state()["day"]})

    def test_groq_에는_긴_뉴스를_잘라_보냄(self):
        with mock.patch.dict(os.environ, {"BOT_STATE_DIR": "/nonexistent"}):
            models = bot.Models(load_config(), State())
        limit = load_config()["max_prompt_chars"]["groq"]
        head, tail = "질문\n\nYour research assistant says:\n", "\n\nToday is 2026-12-23.\n\nProbability: ZZ%"
        long = head + "최신 기사 " + "가" * 30000 + tail
        cut = models.fit("groq", long)
        self.assertEqual(len(cut), limit)
        self.assertTrue(cut.startswith(head + "최신 기사") and cut.endswith(tail))
        self.assertEqual(models.fit("free", long), long)
        self.assertEqual(models.fit("groq", head + "짧음" + tail), head + "짧음" + tail)

    def test_공식_틀의_질문_글에서도_뉴스만_잘림(self):
        """공식 틀의 문장이 바뀌면 뉴스를 못 찾아 안 잘림. 그것을 여기서 알아챔."""
        config = {**self.limits(0, 30), "max_prompt_chars": {"groq": 500}}
        with Rig(config=config, GROQ_API_KEY=GROQ_KEY) as rig:
            text = rig.bot()["text"]
            self.assertEqual(len(rig.server.forecasts), 5, text)
            asked = [c["prompt"] for c in rig.server.llm_calls]
            self.assertTrue(asked and all("Your research assistant says:" in p and "Today is 20" in p for p in asked))
            self.assertFalse(any("No news search was available" in p for p in asked))


class 가벼운_확인(unittest.TestCase):
    def test_토큰이_없으면_조용히_끝남(self):
        for empty in (None, ""):  # 등록 안 한 Secret 은 빈 글자로 들어옴
            with Rig(METACULUS_TOKEN=empty) as rig:
                done = rig.check()
                self.assertEqual((done["code"], done["run"]), (0, "false"))
                self.assertNotIn("::", done["text"])
                self.assertEqual(rig.bot()["code"], 0)
                self.assertEqual(rig.server.llm_calls, [])

    def test_몇_초_안에_끝남(self):
        with Rig([]) as rig:
            start = time.time()
            self.assertEqual(rig.check()["run"], "false")
            self.assertLess(time.time() - start, 3)

    def test_토큰이_틀리면_하루_한_번만_실패로_알림(self):
        with Rig(METACULUS_TOKEN="wrong-token-999999") as rig:
            self.assertEqual([rig.check()["code"], rig.check()["code"]], [1, 0])
            self.assertNotIn("wrong-token-999999", rig.log)

    def test_확인이_막히면_한_시간에_한_번은_봇을_돌림(self):
        with Rig(METACULUS_API_BASE_URL="http://127.0.0.1:9/api") as rig:
            self.assertEqual([rig.check()["run"], rig.check()["run"]], ["true", "false"])

    def test_시즌이_끝나면_알려_줌(self):
        with Rig([], {"tournaments": [{"id": "x", "name": "옛 시즌", "ends": "2020-01-01"}]}) as rig:
            self.assertIn("새 시즌으로 바꿀 것", rig.check()["text"])


class 비밀값(unittest.TestCase):
    def test_토큰과_예측값이_기록과_근거_글에_안_찍힘(self):
        for sabotage in ("", "BINARY"):
            with Rig(OPENROUTER_SPONSORED_KEY=SPONSORED_KEY) as rig:
                rig.server.broken_titles = (sabotage,) if sabotage else ()
                rig.server.fail_comments = 1
                rig.check()
                rig.bot()
                everything = rig.log + str(rig.server.comments) + rig.state_path.read_text("utf-8")
                for secret in (BOT_TOKEN, FREE_KEY, SPONSORED_KEY):
                    self.assertNotIn(secret, everything)
                self.assertNotIn("35.0%", rig.log)
                self.assertNotIn("Reasoning for", rig.log)

    def test_오류_글에_섞인_토큰도_가림(self):
        with mock.patch.dict(os.environ, {"METACULUS_TOKEN": BOT_TOKEN}):
            self.assertEqual(common.redact(f"Token {BOT_TOKEN}!"), "Token ***!")
            self.assertNotIn(BOT_TOKEN, bot.short(RuntimeError(f"x {BOT_TOKEN}")))

    def test_오류_글에_섞인_계정_번호도_가림(self):
        self.assertEqual(common.redact('"user_id":"user_2abcDEF345678"'), '"user_id":"***"')

    def test_저장소에_열쇠처럼_생긴_값이_없음(self):
        for path in ROOT.rglob("*"):
            if path.is_file() and not {".git", ".venv", ".bot_state", "__pycache__"} & set(path.parts):
                self.assertIsNone(re.search(r"sk-[A-Za-z0-9_-]{20,}|[0-9a-f]{40}", path.read_text("utf-8")), path)


class 예약_실행_파일(unittest.TestCase):
    text = (ROOT / ".github/workflows/metaculus-bot.yml").read_text("utf-8")

    def test_한_번에_하나만_돌고_설치는_필요할_때만(self):
        import yaml

        job = yaml.safe_load(self.text)["jobs"]["bot"]
        self.assertIn("concurrency", job)
        for step in job["steps"]:
            if "requirements.txt" in str(step.get("run")) or "setup-python" in str(step.get("uses")):
                self.assertEqual(step["if"], "steps.check.outputs.run == 'true'")

    def test_예약_실행은_공개_저장소에서만_돎(self):
        import yaml

        self.assertEqual(yaml.safe_load(self.text)["jobs"]["bot"]["if"],
                         "github.event_name != 'schedule' || github.repository_visibility == 'public'")

    def test_유료_열쇠는_넘기지_않음(self):
        for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "PERPLEXITY_API_KEY", "EXA_API_KEY"):
            self.assertNotIn(name, self.text)


if __name__ == "__main__":
    unittest.main()
