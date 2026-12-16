# Drill-down queries on facts.db

Run with `sqlite3 -header -column <data>/facts.db "<sql>"`. Tables and columns: `_SCHEMA` in `scripts/facts.py`. Times in `time` and `start` are UTC. `weight` is list $, a weight and not a bill. For 5-hour windows, divide it by `window_weights.five_hour.full` in `report.json`.

Joins:

- `calls k JOIN chats c ON c.id = k.chat`: The session or subagent that made the call.
- `JOIN chats r ON r.id = c.root`: Its session. Puts subagent usage on the session.
- `JOIN turns t ON t.id = k.turn`: The turn, subagent calls included.

## Turns of one chat

```sql
SELECT t.local_start, count(*) AS calls, round(sum(k.tokens) / 1e6, 1) AS m_tokens, round(sum(k.weight), 2) AS weight,
  t.context, substr(replace(t.text, char(10), ' '), 1, 70) AS text
FROM calls k JOIN turns t ON t.id = k.turn
WHERE t.chat LIKE '<chat>%' GROUP BY t.id ORDER BY weight DESC LIMIT 10;
```

## What one skill or command does

```sql
SELECT coalesce(c.kind, 'main chat') AS who, k.model, count(*) AS calls, round(sum(k.weight), 2) AS weight
FROM calls k JOIN chats c ON c.id = k.chat
WHERE k.turn IN (SELECT turn FROM calls WHERE skill = '<name>' OR loaded LIKE '%"<name>"%')
GROUP BY 1, 2 ORDER BY weight DESC;
```

## What filled a limit window

Take `start` and `time` of the window from `SELECT * FROM limits WHERE source = 'limit hit'`.

```sql
SELECT r.name, coalesce(c.kind, 'main chat') AS who, round(sum(k.tokens) / 1e6, 1) AS m_tokens, round(sum(k.weight), 2) AS weight
FROM calls k JOIN chats c ON c.id = k.chat JOIN chats r ON r.id = c.root
WHERE k.time BETWEEN '<start>' AND '<time>' GROUP BY 1, 2 ORDER BY weight DESC;
```

## Reads above a context size

What the part of each main chat prompt above 100k tokens costs in cache reads, as a share of all usage.

```sql
SELECT round(100 * sum(CASE WHEN c.parent IS NULL AND k.cache_read > 100000
  THEN k.w_cache_read * (k.cache_read - 100000) / k.cache_read END) / sum(k.weight), 1) AS share
FROM calls k JOIN chats c ON c.id = k.chat;
```

## Short turns after a break

Turns with at most 3 calls whose first call came over 60 min after the one before.

```sql
WITH s AS (
  SELECT turn, count(*) AS n, max(CASE WHEN idle_min >= 60 AND write_5m + write_1h > 0.5 * (tokens - output) THEN 1 ELSE 0 END) AS cold,
    sum(weight) AS w FROM calls WHERE turn IS NOT NULL GROUP BY turn)
SELECT count(*) AS turns, round(sum(w), 2) AS weight, round(100 * sum(w) / (SELECT sum(weight) FROM calls), 1) AS share
FROM s WHERE cold AND n <= 3;
```

## Subagent models per week

```sql
SELECT strftime('%Y-%W', k.time) AS week, c.kind, k.model, count(DISTINCT k.chat) AS runs, round(sum(k.weight), 2) AS weight
FROM calls k JOIN chats c ON c.id = k.chat WHERE c.parent IS NOT NULL GROUP BY 1, 2, 3 ORDER BY 1, weight DESC;
```
