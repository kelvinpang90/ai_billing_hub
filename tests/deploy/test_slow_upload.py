"""Two uploads that outlast the wait for old nginx workers (AIH-TASK-345).

对应设计 #916 v11 §7「摘流量超时」一行的上传部分。一次部署里两个上传，都拖过 85 秒的等待：

- 第一个在部署前开始，两个接口都能接。它挡着第一次换（api-b）的等待，等 api-b 停下之后才传完：nginx
  收齐才转发，这时会转给还在的 api，所以成功；
- 第二个在流量固定到 api 期间开始，挡着第二次换（api）的等待。旧的 api 停下、新的还没监听时传完：它
  所在的旧工作进程只认 api，所以失败，但模型没有被调用。这是设计认可的代价。

什么时候传完由包装记下的重建命令与容器停止事件决定，不靠定时。
"""

from __future__ import annotations

from load import Load, Profile, SlowUpload
from stack import Events, On, Stack

STILL_WAITING = "nginx workers from before the reload are still running"


def test_an_upload_that_ends_after_its_api_stopped(stack: Stack) -> None:
    first = stack.versions.create("first")
    assert stack.deploy(first).returncode == 0, "the first deploy failed"
    stack.start_provider()
    target = stack.seed()
    stack.assert_serving(first)
    second = stack.versions.create("second")
    old = {service: container.id for service, container in stack.containers().items() if container}
    events_before = stack.usage_events()
    to_api_b = SlowUpload(target, "upload-while-api-b-stops")
    to_api = SlowUpload(target, "upload-while-api-stops")

    def replacing_api_b(events: Events) -> None:
        # 脚本走到这里，流量已经只派给 api
        to_api.start()
        events.wait(old["api-b"], "die")
        to_api_b.finish()

    def replacing_api(events: Events) -> None:
        events.wait(old["api"], "die")
        to_api.finish()

    with stack.events() as events, Load("upload", target, Profile(upload_lanes=0)) as load:
        load.wait_until_answered()
        to_api_b.start()
        outcome = stack.deploy(
            second,
            on=[
                On(r"^compose up .*--force-recreate api-b $", lambda: replacing_api_b(events)),
                On(r"^compose up .*--force-recreate api $", lambda: replacing_api(events)),
            ],
        )
        answers = [to_api_b.result(), to_api.result()]
        died = {service: events.wait(old[service], "die").at for service in ("api-b", "api")}
    print(
        f"\ndeploy with two slow uploads: {outcome.seconds:.0f}s\n{load.summary()}\n"
        + "\n".join(
            f"  {answer.request_id}: {answer.status} {answer.error}, took"
            f" {answer.finished - answer.started:.0f}s"
            for answer in answers
        )
    )

    assert outcome.returncode == 0
    assert outcome.log.count(STILL_WAITING) == 2, "both waits should have run into their limit"
    succeeded, failed = answers
    assert succeeded.ok, succeeded
    assert succeeded.finished > died["api-b"]
    assert failed.status == 424 and "AI_GATEWAY_UNAVAILABLE" in failed.error, failed
    assert failed.finished > died["api"]
    assert failed.request_id not in stack.provider_calls()
    stack.assert_billed_once(load, events_before, others=[succeeded])
    stack.assert_serving(second)
