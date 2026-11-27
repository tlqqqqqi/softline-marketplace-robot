#!/bin/bash
cd /Users/artsch/PycharmProjects/softline_hack
q() { docker compose --env-file .env -f deploy/compose.local.yml exec -T postgres psql -U mprobot -d mprobot -Atc "$1"; }
echo "lots by stage:"; q "select stage, count(*) from lots group by 1 order by 2 desc"
echo "lots by platform:"; q "select platform, count(*) from lots group by 1 order by 2 desc"
echo "deals:"; q "select kp_status, count(*) from deals group by 1"
echo "llm: "; q "select count(*), round(coalesce(sum(cost_usd),0)::numeric,4), sum(case when ok then 0 else 1 end) from llm_calls" 2>&1
echo "kp_files:"; q "select count(*) from kp_files"
echo "stage errors:"; q "select left(stage_error,160), count(*) from lots where stage_error is not null group by 1 order by 2 desc limit 6"
docker compose --env-file .env -f deploy/compose.local.yml logs worker --tail 15 2>&1 | grep -v 'HTTP Request' | cut -c1-220
