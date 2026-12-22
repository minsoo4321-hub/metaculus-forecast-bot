"""흉내 낸 서버를 상대로 처음부터 끝까지 한 번 돌리고 보낸 값을 보여 줌. python tests/demo.py"""
from helpers import Rig

with Rig() as rig:
    print("1) 가벼운 확인:", rig.check()["run"])
    print("2) 봇\n" + rig.bot()["text"])
    print("3) 다시 확인:", rig.check()["run"])
    names = {i: q["type"] for i, q in rig.server.all_questions().items()}
    print("\n보낸 값 (가짜 질문, 가짜 모델 답)")
    for f in rig.server.forecasts:
        value = {k: v for k, v in f.items() if k not in ("question", "source")}
        if "continuous_cdf" in value:
            c = value["continuous_cdf"]
            value = f"continuous_cdf {len(c)}칸, 처음 {c[0]:.4f}, 가운데 {c[len(c) // 2]:.4f}, 끝 {c[-1]:.4f}"
        print(f"- {names[f['question']]} (질문 {f['question']}): {value}")
    print(f"근거 글 {len(rig.server.comments)}개, 비공개 {sum(c['is_private'] for c in rig.server.comments)}개, "
          f"서버가 돌려보낸 예측 {len(rig.server.rejected)}개, 모델 호출 {len(rig.server.llm_calls)}번")
