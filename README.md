# metaculus-forecast-bot

An automated forecasting bot for the [Metaculus FutureEval](https://www.metaculus.com/futureeval/) bot tournaments (the seasonal tournament and MiniBench). It extends the official template in [`forecasting-tools`](https://github.com/Metaculus/forecasting-tools) and runs on GitHub Actions with no human in the loop.

Metaculus의 봇 대회(시즌 본 대회와 2주짜리 MiniBench)에 올라오는 질문을 찾아, AI 모델에게 여러 번 물어 가운데값을 내는 봇입니다.

**지금 상태:** 공식 시험장(점수와 상관없는 연습용 대회)에서 다섯 종류의 질문 10개에 예측을 내는 것을 확인했습니다(2026년 12월 22일). 저장소가 공개인 동안 약 30분마다 새 질문을 확인하도록 만들었습니다.

## 어떻게 동작하나

1. **새 질문 확인** (`check.py`): 아직 답하지 않은 질문이 있는지만 봅니다. 없으면 패키지를 설치하지 않고 몇 초 안에 끝납니다.
2. **예측** (`bot.py`): 뉴스를 찾아본 뒤 모델에게 여러 번 묻고 가운데값을 냅니다. 먼저 닫히는 질문부터 처리합니다.
3. **제출**: 예측과 근거 글을 함께 보냅니다. 질문 하나가 실패해도 나머지는 계속하고, 실패한 질문은 다음 실행에서 다시 합니다.
4. **다음 실행 부르기** (`tick.py`): GitHub 환경의 대기 타이머로 30분을 기다린 뒤 같은 작업을 다시 부릅니다. 기다리는 동안 실행기(runner)는 켜지지 않습니다.

모델이 막히거나 한도에 닿으면 다음 모델로 저절로 넘어갑니다.

## 돈이 나가지 않게

- `config.json`의 `allow_paid_models`가 `false`인 동안에는 유료 모델을 고르지 않고, 호출 직전에 한 번 더 막습니다.
- 대회 주최 측이 지원한 사용료와 공식으로 무료인 모델만 씁니다.
- 하루 호출 횟수에 상한이 있고, 무료 모델은 회사별로 따로 셉니다. `max_calls_per_day`의 `free`는 OpenRouter 몫입니다.

## 지키는 규정

[대회 규정](https://www.metaculus.com/notebooks/28751/futureeval-tournament-rules/)에 맞춰 이렇게 만들었습니다.

- 예측 과정에 사람이 끼지 않습니다. 열려 있는 질문의 예측값은 실행 기록에도 남기지 않습니다.
- 봇을 고칠 때는 이미 끝난 질문이나 흉내 낸 서버로만 시험합니다.
- 다른 참가자의 예측값을 모델에게 넘기지 않습니다.
- 한 사람이 봇 하나만 냅니다.

## 돌리는 법

저장소의 Secret에 아래 이름으로 넣습니다.

| 이름 | 내용 | 꼭 필요한가 |
|---|---|---|
| `METACULUS_TOKEN` | 봇 계정의 토큰 | 필요 |
| `OPENROUTER_API_KEY` | 무료 모델용 키 | 지원받은 사용료가 없으면 필요 |
| `OPENROUTER_SPONSORED_KEY` | 주최 측이 지원한 키 | 선택 |
| `ASKNEWS_CLIENT_ID`, `ASKNEWS_SECRET` | 뉴스 검색 (열쇠가 하나면 `ASKNEWS_API_KEY`) | 선택 |
| `GROQ_API_KEY` | 무료 모델을 더 쓰기 위한 키. 카드를 등록하지 않은 계정인지 확인하고 `config.json`의 `no_card_confirmed`를 켜야 씁니다 | 선택 |

그다음 Actions → metaculus-bot → Run workflow를 누릅니다. 처음에는 `test_area`를 켜고 돌려 보십시오. 점수와 상관없는 공식 시험장에만 냅니다. 끄면(기본값) 진짜 대회에 냅니다.

### 30분마다 스스로 돌게 하기

GitHub의 예약 실행(`schedule`)은 늦거나 빠질 때가 많아 예비로만 둡니다. 대신 한 번 끝날 때마다 다음 실행을 부릅니다. 처음 한 번만 설정하면 됩니다.

1. `Settings` → `Environments`에서 `tick` 환경을 엽니다. 없으면 `New environment`로 만듭니다.
2. `Wait timer`를 켜고 `30`을 넣은 뒤 `Save protection rules`를 누릅니다.
3. `Actions` → `metaculus-bot` → `Run workflow`를 누르고, 나온 칸은 그대로 둔 채 초록 단추를 누릅니다.

- 타이머가 꺼져 있으면 다음 실행을 부르지 않고 안내만 남기고 멈춥니다.
- 실행이 겹치면 가장 늦게 시작한 것만 남아 줄은 늘 하나로 줄어듭니다.
- 봇이 실패해도 이어지고, 실패 표시는 하루에 한 번만 남깁니다.
- 무료 계정의 대기 타이머는 공개 저장소에서만 쓸 수 있어, 비공개에서는 이어 부르지 않습니다.
- 멈추려면 `Actions` → `metaculus-bot`에서 `Disable workflow`를 누르고, 기다리는 실행을 취소합니다.

## 시험

Python 3.12에서 돌립니다. 진짜 서버는 부르지 않습니다.

```
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/python -m unittest discover -s tests   # 자동 시험, 약 4분
.venv/bin/python tests/demo.py                   # 처음부터 끝까지 한 번
```

## 만든 방법과 라이선스

코드는 AI 코딩 도구인 Claude Code로 만들었습니다. MIT 라이선스이며, 바탕이 된 `forecasting-tools`도 MIT 라이선스입니다.
