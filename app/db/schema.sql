-- PostgreSQL 表结构（docs/web-migration.md 6.5）。
-- 每条语句都可以重复执行（IF NOT EXISTS）。apply_schema 在一个事务里运行整个文件。

-- 同时启动多个进程时，串行化建表。事务级锁在事务结束时自动释放。
-- 727274 是本项目固定使用的锁编号，与其他用途的 advisory lock 不冲突。
SELECT pg_advisory_xact_lock(727274);

-- 会话。一行一个会话，与一个沙箱一一对应（D4）。
-- 删除是软删除：只设置 deleted_at，行保留。
CREATE TABLE IF NOT EXISTS sessions (
    id            text PRIMARY KEY,
    title         text NOT NULL DEFAULT '',
    sandbox_id    text,
    sandbox_tool  text,
    sandbox_state text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    deleted_at    timestamptz
);

-- 会话列表只查未删除的会话，按创建时间倒序。部分索引只包含未删除的行。
CREATE INDEX IF NOT EXISTS sessions_active_created
    ON sessions (created_at DESC)
    WHERE deleted_at IS NULL;

-- 对话记录，用于恢复上下文。id 是自增序号，同一会话内按 id 排序即为发生顺序。
CREATE TABLE IF NOT EXISTS messages (
    id          bigserial PRIMARY KEY,
    session_id  text NOT NULL REFERENCES sessions (id),
    role        text NOT NULL CHECK (role IN ('system', 'user', 'assistant', 'tool')),
    content     text NOT NULL DEFAULT '',
    tool_calls  jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS messages_session_order
    ON messages (session_id, id);

-- 任务。data 保存整条任务记录（即原 job.json 的内容）。
-- session_id、state、updated_at 是 data 中同名字段的列副本，只用于查询。
CREATE TABLE IF NOT EXISTS jobs (
    job_id      text PRIMARY KEY CHECK (job_id ~ '^job-[0-9a-f]{12}$'),
    session_id  text REFERENCES sessions (id),
    state       text NOT NULL,
    data        jsonb NOT NULL,
    updated_at  timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS jobs_session
    ON jobs (session_id);

CREATE INDEX IF NOT EXISTS jobs_updated_at
    ON jobs (updated_at DESC);

-- 状态转换记录，每行是一次转换。from_state 在写入时取自同一任务的上一行 to_state，第一行为 NULL。
CREATE TABLE IF NOT EXISTS job_history (
    id          bigserial PRIMARY KEY,
    job_id      text NOT NULL REFERENCES jobs (job_id),
    from_state  text,
    to_state    text NOT NULL,
    at          timestamptz NOT NULL,
    note        text
);

CREATE INDEX IF NOT EXISTS job_history_job
    ON job_history (job_id, id);

-- 附件（图片）。id 是内容的 sha256，形如 sha256:...，相同内容只存一行。
CREATE TABLE IF NOT EXISTS attachments (
    id          text PRIMARY KEY CHECK (id LIKE 'sha256:%'),
    cos_key     text NOT NULL,
    media_type  text NOT NULL,
    size        bigint NOT NULL CHECK (size >= 0)
);

-- 导出文件与预览图在 COS 中的位置。
CREATE TABLE IF NOT EXISTS artifacts (
    id          bigserial PRIMARY KEY,
    job_id      text NOT NULL REFERENCES jobs (job_id),
    kind        text NOT NULL,
    cos_key     text NOT NULL,
    sha256      text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS artifacts_job
    ON artifacts (job_id);
