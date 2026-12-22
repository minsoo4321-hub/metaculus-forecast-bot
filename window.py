"""대회 질문이 언제 열리고 얼마나 열려 있는지 시각만 셈. 질문 글과 예측값은 안 찍음."""
import json, os, time, urllib.parse, urllib.request, collections, datetime as dt
from common import load_config, tournaments
token = os.environ["METACULUS_TOKEN"].strip()
KINDS = ["binary", "numeric", "multiple_choice", "date", "discrete", "conditional", "group_of_questions"]
def get(url):
    r = urllib.request.Request(url, headers={"Authorization": f"Token {token}", "User-Agent": "forecast-bot-check/1.0"})
    with urllib.request.urlopen(r, timeout=30) as f:
        return json.loads(f.read())
def t(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
now = dt.datetime.now(dt.timezone.utc)
print("지금(UTC)", now.strftime("%m-%d %H:%M"))
for cup in tournaments(load_config()):
    rows = []
    for status in ("open", "upcoming", "closed", "resolved"):
        got = []
        for page in range(3):
            q = {"limit": 100, "offset": page * 100, "order_by": "-published_time", "with_cp": "true", "forecast_type": KINDS, "statuses": [status], "tournaments": [cup["id"]]}
            data = get("https://www.metaculus.com/api/posts/?" + urllib.parse.urlencode(q, doseq=True))
            got += data["results"]
            time.sleep(3.5)
            if len(data["results"]) < 100:
                break
        n = 0
        for p in got:
            for q in ([p["question"]] if p.get("question") else (p.get("group_of_questions") or {}).get("questions", [])):
                n += 1
                mine = bool((q.get("my_forecasts") or {}).get("history"))
                rows.append((t(q.get("open_time")), t(q.get("scheduled_close_time")), t(q.get("actual_close_time")), status, mine))
        print(f"{cup['name']} {status}: 글 {len(got)}개, 질문 {n}개")
    done = [r for r in rows if r[0] and (r[2] or r[1])]
    hours = collections.Counter(round(((r[2] or r[1]) - r[0]).total_seconds() / 3600, 1) for r in done)
    print("  열려 있던 시간(시간: 개수)", sorted(hours.items(), key=lambda x: -x[1])[:8])
    print("  열린 시각(UTC 시)", sorted(collections.Counter(r[0].hour for r in done).items()))
    print("  열린 날", sorted(collections.Counter(r[0].strftime("%m-%d") for r in done).items())[-25:])
    print("  내가 낸 것", sum(r[4] for r in rows))
    for r in sorted((r for r in done if r[0] > now - dt.timedelta(days=4)), key=lambda r: r[0])[-14:]:
        print("   ", r[3], "열림", r[0].strftime("%m-%d %H:%M"), "닫힘", (r[2] or r[1]).strftime("%m-%d %H:%M"))
