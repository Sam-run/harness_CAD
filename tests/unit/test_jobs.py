"""任务记录：状态机、读改写、列表。移植自 tests/js 中与 lib/jobs.js 相关的断言。"""

import asyncio

import pytest

from app.services.jobs import (
    JOB_ID_PATTERN,
    STATES,
    TRANSITIONS,
    JobError,
    MemoryJobRepository,
    create_job,
    list_jobs,
    load_job,
    mutate_job,
    new_job_id,
    state_path,
    update_job,
)


def run(coro):
    return asyncio.run(coro)


def make_job(repo, **kwargs):
    return run(create_job(repo, request=kwargs.pop("request", "做一个法兰"), **kwargs))


# ---------------------------------------------------------------- 状态机


def test_状态路径_最短合法路径():
    assert state_path("MODELING", "MODELING") == []
    assert state_path("MODELING", "COMPLETED") == ["VALIDATING", "EXPORTING", "COMPLETED"]
    assert state_path("COMPLETED", "MODELING") == ["MODELING"]
    assert state_path("FAILED", "MODELING") == ["REPAIRING", "MODELING"]
    assert state_path("COMPLETED", "CREATED") is None


def test_状态路径_REVIEWING只在目标或起点是它时才出现():
    assert state_path("MODELING", "COMPLETED") == ["VALIDATING", "EXPORTING", "COMPLETED"]
    assert state_path("VALIDATING", "REVIEWING") == ["REVIEWING"]
    assert state_path("REVIEWING", "EXPORTING") == ["EXPORTING"]
    assert state_path("REVIEWING", "COMPLETED") == ["COMPLETED"]
    assert state_path("EXPORTING", "REVIEWING") == ["REVIEWING"]
    assert state_path("COMPLETED", "REVIEWING") == ["REVIEWING"]


def test_转换表_每个状态都有条目且只引用合法状态():
    assert set(TRANSITIONS) == set(STATES)
    for targets in TRANSITIONS.values():
        assert set(targets) <= set(STATES)


# ---------------------------------------------------------------- 创建与读取


def test_新_ID_符合格式():
    for _ in range(20):
        assert JOB_ID_PATTERN.fullmatch(new_job_id())


def test_创建任务_记录结构():
    repo = MemoryJobRepository()
    job = make_job(repo, session_id="s1", image_ids=["sha256:ab"])
    assert job["job_id"].startswith("job-")
    assert job["result_stem"] == job["job_id"]
    assert job["session_id"] == "s1"
    assert job["state"] == "CREATED"
    assert job["image_ids"] == ["sha256:ab"]
    assert job["confirmations"] == []
    assert job["progress"] == {} and job["repairs"] == 0 and job["review_gate"] is False
    assert job["history"] == [{"at": job["created_at"], "state": "CREATED"}]
    assert job["error"] is None and job["scene"] is None and job["plan"] is None


def test_创建任务_没有会话和图片时默认为空():
    repo = MemoryJobRepository()
    job = make_job(repo)
    assert job["session_id"] is None
    assert job["image_ids"] == []


def test_创建任务_初始历史写入仓库():
    repo = MemoryJobRepository()
    job = make_job(repo)
    assert repo.history(job["job_id"]) == [{"at": job["created_at"], "state": "CREATED"}]


def test_读取_旧记录补上执行字段():
    repo = MemoryJobRepository()
    job_id = "job-0123456789ab"
    run(repo.save({"job_id": job_id, "state": "MODELING", "request": "old", "updated_at": "2026-01-01T00:00:00.000Z"}))
    job = run(load_job(repo, job_id))
    assert job["plan_at"] is None
    assert job["progress"] == {} and job["extra_jobs"] == [] and job["repair_log"] == []
    assert job["review_gate"] is False and job["review_decision"] is None
    assert job["state"] == "MODELING"


def test_读取_任务ID格式不对():
    repo = MemoryJobRepository()
    for bad in ["../etc", "job-XYZ", "job-0123456789AB", "job-0123456789ab\n", "job-0123456789a", None]:
        with pytest.raises(JobError, match="任务 ID 格式不对"):
            run(load_job(repo, bad))


def test_读取_不存在的任务():
    with pytest.raises(JobError, match="没有找到任务 job-0123456789ab"):
        run(load_job(MemoryJobRepository(), "job-0123456789ab"))


# ---------------------------------------------------------------- 更新


def test_更新_合法转换写入历史和note():
    repo = MemoryJobRepository()
    job = make_job(repo)
    job_id = job["job_id"]
    run(update_job(repo, job_id, {}, state="ANALYZING"))
    run(update_job(repo, job_id, {}, state="PLANNING", note="分析完成"))
    got = run(load_job(repo, job_id))
    assert got["state"] == "PLANNING"
    assert [h["state"] for h in got["history"]] == ["CREATED", "ANALYZING", "PLANNING"]
    assert got["history"][2]["note"] == "分析完成"
    assert "note" not in got["history"][1]
    assert [h["state"] for h in repo.history(job_id)] == ["CREATED", "ANALYZING", "PLANNING"]


def test_更新_多步状态依次经过():
    repo = MemoryJobRepository()
    job = make_job(repo)
    run(update_job(repo, job["job_id"], {}, state="ANALYZING"))
    run(update_job(repo, job["job_id"], {}, state="PLANNING"))
    run(update_job(repo, job["job_id"], {}, state="MODELING"))

    async def walk():
        return await mutate_job(
            repo,
            job["job_id"],
            lambda j: {"states": ["VALIDATING", "EXPORTING", "COMPLETED"], "patch": {"plan_at": "t"}},
        )

    got = run(walk())
    assert got["state"] == "COMPLETED"
    assert [h["state"] for h in got["history"]][-3:] == ["VALIDATING", "EXPORTING", "COMPLETED"]
    assert got["plan_at"] == "t"


def test_更新_非法转换报错且不保存():
    repo = MemoryJobRepository()
    job = make_job(repo)
    with pytest.raises(JobError) as info:
        run(update_job(repo, job["job_id"], {"request": "改了"}, state="COMPLETED"))
    assert str(info.value) == f"任务 {job['job_id']} 不能从 CREATED 转到 COMPLETED"
    stored = run(load_job(repo, job["job_id"]))
    assert stored["state"] == "CREATED"
    assert stored["request"] == "做一个法兰"
    assert len(stored["history"]) == 1


def test_更新_多步中途非法也不保存部分结果():
    repo = MemoryJobRepository()
    job = make_job(repo)
    with pytest.raises(JobError):
        run(mutate_job(repo, job["job_id"], lambda j: {"states": ["ANALYZING", "COMPLETED"]}))
    stored = run(load_job(repo, job["job_id"]))
    assert stored["state"] == "CREATED"
    assert len(stored["history"]) == 1


def test_更新_同一状态不算转换():
    repo = MemoryJobRepository()
    job = make_job(repo)
    got = run(update_job(repo, job["job_id"], {"request": "新需求"}, state="CREATED"))
    assert got["request"] == "新需求"
    assert len(got["history"]) == 1
    assert len(repo.history(job["job_id"])) == 1


def test_更新_不传state只改字段():
    repo = MemoryJobRepository()
    job = make_job(repo)
    got = run(update_job(repo, job["job_id"], {"repairs": 2}))
    assert got["repairs"] == 2 and got["state"] == "CREATED"
    assert len(got["history"]) == 1


def test_变更函数返回None时不保存():
    repo = MemoryJobRepository()
    job = make_job(repo)
    got = run(mutate_job(repo, job["job_id"], lambda j: None))
    assert got["updated_at"] == job["updated_at"]


def test_变更函数返回空字典仍然保存():
    # 与 JS 一致：{} 是一次变更，会刷新 updated_at。只有 None 才表示不改。
    repo = MemoryJobRepository()
    job = make_job(repo)
    run(asyncio.sleep(0.002))
    got = run(mutate_job(repo, job["job_id"], lambda j: {}))
    assert got["updated_at"] > job["updated_at"]
    assert run(load_job(repo, job["job_id"]))["updated_at"] == got["updated_at"]


def test_变更函数可以是协程():
    repo = MemoryJobRepository()
    job = make_job(repo)

    async def change(j):
        await asyncio.sleep(0)
        return {"patch": {"repairs": j["repairs"] + 1}}

    got = run(mutate_job(repo, job["job_id"], change))
    assert got["repairs"] == 1


def test_并发读改写不丢更新():
    repo = MemoryJobRepository()
    job = make_job(repo)
    job_id = job["job_id"]

    async def bump(j):
        # 让出事件循环，让其他协程有机会在读和写之间插入。没有锁时会丢更新。
        await asyncio.sleep(0)
        return {"patch": {"repairs": j["repairs"] + 1}}

    async def many():
        await asyncio.gather(*(mutate_job(repo, job_id, bump) for _ in range(20)))

    run(many())
    assert run(load_job(repo, job_id))["repairs"] == 20


def test_内存仓库_返回副本():
    repo = MemoryJobRepository()
    job = make_job(repo)
    got = run(load_job(repo, job["job_id"]))
    got["history"].append({"state": "X"})
    got["progress"]["step"] = "done"
    again = run(load_job(repo, job["job_id"]))
    assert again["history"] == job["history"]
    assert again["progress"] == {}


def test_JobError_是异常类():
    assert issubclass(JobError, Exception)


# ---------------------------------------------------------------- 列表


def test_列表_按更新时间倒序并截断请求文字():
    repo = MemoryJobRepository()
    old = make_job(repo, request="old")
    new = make_job(repo, request="字" * 80)
    run(update_job(repo, old["job_id"], {"request": "old"}))
    # 让 old 的 updated_at 最新
    run(update_job(repo, old["job_id"], {"repairs": 1}))
    items = run(list_jobs(repo))
    assert [i["job_id"] for i in items] == [old["job_id"], new["job_id"]]
    assert set(items[0]) == {"job_id", "state", "updated_at", "request"}
    assert items[1]["request"] == "字" * 60
    assert items[0]["request"] == "old"


def test_列表_跳过ID格式不对的记录():
    repo = MemoryJobRepository()
    job = make_job(repo)
    run(repo.save({"job_id": "not-a-job", "state": "CREATED", "updated_at": "9999", "request": "x"}))
    items = run(list_jobs(repo))
    assert [i["job_id"] for i in items] == [job["job_id"]]


def test_列表_空仓库返回空():
    assert run(list_jobs(MemoryJobRepository())) == []
