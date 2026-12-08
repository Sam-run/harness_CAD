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

-- 会话归属。没有登录，按浏览器 cookie 里的随机 ID 区分使用者（见 app/api/deps.py 的 get_owner_id）。
-- 加这一列之前创建的会话 owner_id 为空，任何使用者都查不到它们；行和对话记录仍然保留。
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS owner_id text;

CREATE INDEX IF NOT EXISTS sessions_owner_active
    ON sessions (owner_id, created_at DESC)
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

-- 用户消息附带的图片附件 ID（形如 sha256:...），按上传顺序排列。没有图片时为 NULL。
ALTER TABLE messages ADD COLUMN IF NOT EXISTS attachment_ids jsonb;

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


-- 异步任务（分析、规划、建模）。与 jobs 分开：jobs 是一个 CAD 任务的完整生命周期，
-- 这里是一次 HTTP 异步调用的状态，任务 ID 形如 ana-/plan-/build-<12 位十六进制>。
-- data 保存 AnalysisTask 的全部字段（plan、scene、request、repairs、reviews 等），服务重启后从这里恢复。
CREATE TABLE IF NOT EXISTS async_tasks (
    task_id     text PRIMARY KEY CHECK (task_id ~ '^(ana|plan|build)-[0-9a-f]{12}$'),
    session_id  text NOT NULL REFERENCES sessions (id),
    kind        text NOT NULL CHECK (kind IN ('analysis', 'plan', 'build')),
    status      text NOT NULL CHECK (status IN ('running', 'completed', 'failed')),
    data        jsonb NOT NULL,
    finished_at timestamptz,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS async_tasks_session
    ON async_tasks (session_id, kind, status);


-- 对话状态（pydantic-ai 的消息历史，整条序列化）。每个会话一行，多轮对话共用。
-- waiting_call_ids 非空时表示有澄清问题等待用户作答；为空表示可以发送下一条消息。
CREATE TABLE IF NOT EXISTS chat_states (
    session_id       text PRIMARY KEY REFERENCES sessions (id),
    history          jsonb NOT NULL DEFAULT '[]'::jsonb,
    waiting_call_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    waiting_questions jsonb NOT NULL DEFAULT '[]'::jsonb,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

-- 对话式建模（docs/agent-chat-redesign.md 4.4）。以下两张表只追加，不改旧表。

-- 一个会话里的 CAD 版本。每次 run_freecad 成功产出一个版本，version 在会话内从 1 递增。
CREATE TABLE IF NOT EXISTS cad_versions (
    id          bigserial PRIMARY KEY,
    session_id  text NOT NULL REFERENCES sessions (id),
    version     integer NOT NULL,
    message_id  bigint REFERENCES messages (id),
    code        text NOT NULL,
    parts       jsonb NOT NULL,
    changes     jsonb NOT NULL DEFAULT '{}'::jsonb,
    files       jsonb NOT NULL DEFAULT '{}'::jsonb,
    previews    jsonb NOT NULL DEFAULT '{}'::jsonb,
    is_current  boolean NOT NULL DEFAULT false,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (session_id, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS cad_versions_one_current
    ON cad_versions (session_id) WHERE is_current;

-- 一轮对话的事件流，用于刷新后重放和 SSE 断线续传。
CREATE TABLE IF NOT EXISTS turn_events (
    id          bigserial PRIMARY KEY,
    session_id  text NOT NULL REFERENCES sessions (id),
    turn_id     text NOT NULL,
    seq         integer NOT NULL,
    event       jsonb NOT NULL,
    UNIQUE (turn_id, seq)
);

CREATE INDEX IF NOT EXISTS turn_events_session ON turn_events (session_id, id);
