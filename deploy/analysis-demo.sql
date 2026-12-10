-- 自然语言问数（T10/M5）的真实联调准备脚本：PostgreSQL 16 演示数据 + 只读账号。
--
-- 本机当前没有运行 PostgreSQL，因此该脚本未在本轮执行；它是真实联调前的一次性准备，
-- 自动化测试使用 SQLite 临时库验证执行器与 SQL 策略。执行方式（以超级用户连接业务库）：
--
--   psql "postgresql://postgres@127.0.0.1:5432/langnexa_demo" -f deploy/analysis-demo.sql
--
-- 然后把 LangNexa 的“数据源”指向：
--   主机 127.0.0.1、端口 5432、库 langnexa_demo、schema analysis_demo、
--   用户名 langnexa_reader、密码 <与下方一致的强密码>。
-- 该账号只授予 USAGE + SELECT，且默认事务只读；即使 AST 校验被绕过，写入也会被数据库拒绝。

CREATE SCHEMA IF NOT EXISTS analysis_demo;

CREATE TABLE IF NOT EXISTS analysis_demo.customers (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        text NOT NULL,
    region      text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE analysis_demo.customers IS '演示客户';
COMMENT ON COLUMN analysis_demo.customers.name IS '客户名称';
COMMENT ON COLUMN analysis_demo.customers.region IS '所属区域';

CREATE TABLE IF NOT EXISTS analysis_demo.orders (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id  bigint NOT NULL REFERENCES analysis_demo.customers (id),
    amount       numeric(12, 2) NOT NULL CHECK (amount >= 0),
    status       text NOT NULL,
    ordered_at   timestamptz NOT NULL
);
COMMENT ON TABLE analysis_demo.orders IS '演示订单';
COMMENT ON COLUMN analysis_demo.orders.amount IS '订单金额（元）';

INSERT INTO analysis_demo.customers (name, region) VALUES
    ('华东贸易', '华东'),
    ('华南制造', '华南'),
    ('华北零售', '华北')
ON CONFLICT DO NOTHING;

INSERT INTO analysis_demo.orders (customer_id, amount, status, ordered_at)
SELECT c.id, v.amount, v.status, v.ordered_at
FROM (VALUES
    ('华东贸易', 1280.00, 'PAID',    timestamptz '2026-10-03 10:00+08'),
    ('华东贸易',  640.50, 'PAID',    timestamptz '2026-11-11 14:30+08'),
    ('华南制造', 3200.00, 'PENDING', timestamptz '2026-11-20 09:15+08'),
    ('华北零售',  980.00, 'PAID',    timestamptz '2026-11-28 18:45+08')
) AS v(customer, amount, status, ordered_at)
JOIN analysis_demo.customers c ON c.name = v.customer
WHERE NOT EXISTS (SELECT 1 FROM analysis_demo.orders);

-- 只读账号。请先替换下面的占位密码，且不要把它提交到版本库。
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'langnexa_reader') THEN
        CREATE ROLE langnexa_reader LOGIN PASSWORD 'REPLACE_WITH_A_STRONG_PASSWORD';
    END IF;
END
$$;

GRANT CONNECT ON DATABASE langnexa_demo TO langnexa_reader;
GRANT USAGE ON SCHEMA analysis_demo TO langnexa_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA analysis_demo TO langnexa_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA analysis_demo GRANT SELECT ON TABLES TO langnexa_reader;
ALTER ROLE langnexa_reader SET default_transaction_read_only = on;

-- 联调验收：以下三条必须以“权限不足/只读事务”失败，证明账号没有写权限。
--   psql "postgresql://langnexa_reader:<密码>@127.0.0.1:5432/langnexa_demo" -c \
--     "INSERT INTO analysis_demo.orders (customer_id, amount, status, ordered_at) \
--      VALUES (1, 1, 'PAID', now())"
--   psql ... -c "UPDATE analysis_demo.customers SET name = 'x'"
--   psql ... -c "CREATE TABLE analysis_demo.should_fail (id int)"
