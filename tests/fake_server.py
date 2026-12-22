"""흉내 낸 Metaculus 와 모델 서버. 가짜 자료임.

주소와 응답 모양은 공식 패키지 forecasting-tools 0.3.7 이 읽고 보내는 코드를 보고 맞춤.
CDF 검사 규칙(칸 수, 최소 증가폭, 최대 증가폭, 닫힌 끝)도 그 패키지의 설명을 따름. 진짜 서버와 다를 수 있음.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BOT_TOKEN = "fake-metaculus-token-1234567890"
NOW = datetime.now(timezone.utc)


def iso(**delta) -> str:
    return (NOW + timedelta(**delta)).isoformat().replace("+00:00", "Z")


def question(id_: int, type_: str, title: str, **extra) -> dict:
    return {
        "id": id_, "type": type_, "title": title, "status": "open",
        "description": "예시 배경", "resolution_criteria": "예시 기준", "fine_print": "",
        "open_time": iso(hours=-1), "scheduled_close_time": iso(hours=2), "scheduled_resolve_time": iso(days=5),
        "cp_reveal_time": iso(hours=2), "unit": "", "question_weight": 1.0, "include_bots_in_aggregates": True,
        "my_forecasts": {"history": [], "latest": None, "score_data": {}},
        # 남의 예측값. 봇이 모델에게 넘기면 안 되는 값이라 눈에 띄는 숫자를 넣어 둠
        "aggregations": {"recency_weighted": {"latest": {"centers": [0.77123]}, "history": []}},
        **extra,
    }


def scale(low: float, high: float, bins: int = 200, **extra) -> dict:
    return {"scaling": {"range_min": low, "range_max": high, "zero_point": None, "inbound_outcome_count": bins,
                        "nominal_min": None, "nominal_max": None, "continuous_range": None}, **extra}


def post(id_: int, tournament: str, body: dict) -> dict:
    return {
        "id": id_, "title": "글", "published_at": iso(hours=-1), "nr_forecasters": 3, "forecasts_count": 3,
        "projects": {"default_project": {"id": 1, "visibility": "normal"}, "category": [],
                     "tournament": [{"slug": tournament}]},
        **body,
    }


def default_posts() -> list[dict]:
    day = 86400
    start = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
    return [
        post(101, "minibench", {"question": question(1001, "binary", "BINARY 예시: 비가 올까?")}),
        post(102, "minibench", {"question": question(1002, "multiple_choice", "CHOICE 예시: 어느 색?",
                                                     options=["Red", "Blue", "Green"], group_variable="")}),
        post(103, "minibench", {"question": question(1003, "numeric", "NUMERIC 예시: 몇 도?",
                                                     **scale(0, 100, open_lower_bound=False, open_upper_bound=True))}),
        post(104, "33121", {"question": question(1004, "date", "DATE 예시: 언제?",
                                                 **scale(start, start + 100 * day, open_lower_bound=False, open_upper_bound=True))}),
        post(105, "33121", {"question": question(1005, "discrete", "DISCRETE 예시: 몇 개?",
                                                 **scale(-0.5, 10.5, 11, open_lower_bound=False, open_upper_bound=False))}),
    ]


class FakeServer:
    def __init__(self, posts: list[dict] | None = None) -> None:
        self.posts = default_posts() if posts is None else posts
        self.forecasts: list[dict] = []  # 받아들인 예측
        self.comments: list[dict] = []
        self.rejected: list[str] = []  # 형식이 틀려 돌려보낸 것
        self.llm_calls: list[dict] = []
        self.broken_titles: tuple[str, ...] = ()  # 이 말이 든 질문은 모델이 500 을 냄
        self.fail_comments = 0  # 앞으로 몇 번 근거 글을 거절할지
        self.key_status: dict[str, int] = {}  # 열쇠마다 돌려줄 오류. 예: {"sponsored": 402}
        self.sloppy = False  # 모델이 정해진 마지막 줄 형식을 안 지킴
        self.binary_answers: list[int] = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def reply(self, status: int, body) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                url = urlparse(self.path)
                if self.headers.get("Authorization") != f"Token {BOT_TOKEN}":
                    return self.reply(401, {"detail": "Invalid token."})
                if url.path != "/api/posts/":
                    return self.reply(404, {"detail": "not found"})
                query = parse_qs(url.query)
                wanted = query["tournaments"][0]
                offset, limit = int(query["offset"][0]), int(query["limit"][0])
                with fake.lock:
                    found = [p for p in fake.posts if p["projects"]["tournament"][0]["slug"] == wanted]
                    self.reply(200, {"count": len(found), "results": found[offset:offset + limit]})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/chat/completions"):
                    with fake.lock:
                        return self.reply(*fake.answer(self.path, body, self.headers.get("Authorization", "")))
                if self.headers.get("Authorization") != f"Token {BOT_TOKEN}":
                    return self.reply(401, {"detail": "Invalid token."})
                with fake.lock:
                    if self.path == "/api/questions/forecast/":
                        return self.reply(*fake.take_forecasts(body))
                    if self.path == "/api/comments/create/":
                        if fake.fail_comments > 0:
                            fake.fail_comments -= 1
                            return self.reply(400, {"detail": "흉내 낸 거절"})
                        fake.comments.append(body)
                        return self.reply(201, {"id": len(fake.comments)})
                self.reply(404, {"detail": "not found"})

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.http.shutdown()
        self.http.server_close()

    # ------------------------------------------------------------ 예측 받기

    def all_questions(self) -> dict[int, dict]:
        found = {}
        for p in self.posts:
            for q in p.get("group_of_questions", {}).get("questions", []) + ([p["question"]] if p.get("question") else []):
                found[q["id"]] = q
        return found

    def take_forecasts(self, body) -> tuple[int, dict]:
        questions = self.all_questions()
        for item in body:
            q = questions.get(item["question"])
            problem = "없는 질문" if q is None else self.problem_with(item, q)
            if problem:
                self.rejected.append(problem)
                return 400, {"detail": problem}
        for item in body:
            self.forecasts.append(item)
            entry = {"start_time": time.time(), "end_time": None, "forecast_values": [0.5, 0.5]}
            mine = questions[item["question"]]["my_forecasts"]
            mine["history"].append(entry)
            mine["latest"] = entry
        return 201, {}

    @staticmethod
    def problem_with(item: dict, q: dict) -> str | None:
        if q["type"] == "binary":
            p = item.get("probability_yes")
            return None if isinstance(p, float) and 0.001 <= p <= 0.999 else "확률이 범위 밖"
        if q["type"] == "multiple_choice":
            p = item.get("probability_yes_per_category") or {}
            if set(p) != set(q["options"]):
                return "보기 이름이 다름"
            ok = abs(sum(p.values()) - 1) < 1e-6 and all(0.001 <= v <= 0.999 for v in p.values())
            return None if ok else "합이 1이 아님"
        cdf, bins = item.get("continuous_cdf") or [], q["scaling"]["inbound_outcome_count"]
        if len(cdf) != bins + 1:
            return f"CDF 칸 수가 {len(cdf)}"
        steps = [b - a for a, b in zip(cdf, cdf[1:])]
        if min(steps) < 0.01 / bins - 1e-9:
            return "CDF 증가폭이 너무 작음"
        if max(steps) > 0.2 * 200 / bins + 1e-9:
            return "CDF 증가폭이 너무 큼"
        if (cdf[0] < 0.001) if q["open_lower_bound"] else (cdf[0] != 0):
            return "CDF 시작값이 틀림"
        if (cdf[-1] > 0.999) if q["open_upper_bound"] else (cdf[-1] != 1):
            return "CDF 끝값이 틀림"
        return None

    # ------------------------------------------------------------ 모델 흉내

    def answer(self, path: str, body: dict, auth: str) -> tuple[int, dict]:
        prompt = body["messages"][-1]["content"]
        self.llm_calls.append({"path": path, "model": body["model"], "prompt": prompt, "auth": auth})
        for part, status in self.key_status.items():
            if part in auth:
                message = "흉내 낸 거절"
                if status == 429:  # Groq 의 글은 흔히 보이는 모양을 흉내 낸 것. 진짜 응답은 못 봄
                    message = ("Rate limit reached for model on tokens per day (TPD): Limit 200000"
                               if path.startswith("/groq") else "Rate limit exceeded: free-models-per-day")
                return status, {"error": {"message": message, "code": status}}
        if any(title in prompt for title in self.broken_titles):
            return 500, {"error": {"message": "흉내 낸 고장", "code": 500}}
        text = self.parsed(prompt) if "convert the text to the following" in prompt else self.reasoned(prompt)
        return 200, {
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }

    def reasoned(self, prompt: str) -> str:
        if "Percentile 10: YYYY-MM-DD" in prompt:
            final = "\n".join(f"Percentile {p}: {d}" for p, d in zip(
                (10, 20, 40, 60, 80, 90),
                ("2027-01-10", "2027-01-15", "2027-01-25", "2027-02-05", "2027-02-20", "2027-03-05")))
        elif "Percentile 10: XX" in prompt:
            values = (1, 2, 3, 4, 6, 8) if "DISCRETE" in prompt else (12, 15.5, 20, 25, 32, 41)
            final = "\n".join(f"Percentile {p}: {v}" for p, v in zip((10, 20, 40, 60, 80, 90), values))
        elif "Option_A: Probability_A" in prompt:
            final = "Red: 60%\nBlue: 30%\nGreen: 10%"
        else:
            final = f"Probability: {self.binary_answers.pop(0) if self.binary_answers else 35}%"
        if self.sloppy:
            final = "My answer follows. " + final.replace("\n", " / ")
        return f"Reasoning for the example question.\n\n{final}"

    @staticmethod
    def parsed(prompt: str) -> str:
        """정리 담당 모델. 본문에서 숫자를 뽑아 JSON 으로 돌려줌."""
        import re

        text = prompt.split("START TEXT")[1].split("END TEXT")[0]
        dates = re.findall(r"Percentile (\d+): (\d{4}-\d\d-\d\d)", text)
        numbers = dates or re.findall(r"Percentile (\d+): ([\d.]+)", text)
        if numbers:
            return json.dumps([{"percentile": int(p) / 100, "value": v if dates else float(v)} for p, v in numbers])
        if "Red:" in text:
            return json.dumps({"predicted_options": [
                {"option_name": n, "probability": int(re.search(rf"{n}: (\d+)%", text).group(1)) / 100}
                for n in ("Red", "Blue", "Green")]})
        return json.dumps({"prediction_in_decimal": int(re.search(r"Probability: (\d+)%", text).group(1)) / 100})
