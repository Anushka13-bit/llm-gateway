"""Generate the Grafana dashboard. Usage: python -m dashboard.build"""

import json
from pathlib import Path

OUT = Path(__file__).parent / "grafana/dashboards/gateway.json"
SOURCE = {"type": "grafana-postgresql-datasource", "uid": "gateway-pg"}
WHERE = "FROM requests WHERE $__timeFilter(created_at)"
BUCKET = "$__timeGroupAlias(created_at, $__interval)"

# title, kind, unit, width, SQL
PANELS = [
    ("Spend", "stat", "currencyUSD", 6, f"SELECT coalesce(sum(cost_usd), 0)::float AS spend {WHERE}"),
    ("Requests", "stat", "short", 6, f"SELECT count(*) AS requests {WHERE}"),
    (
        "Server error rate",
        "stat",
        "percentunit",
        6,
        f"SELECT coalesce(avg((status = 'error')::int), 0)::float AS errors {WHERE}",
    ),
    (
        "p95 gateway overhead",
        "stat",
        "ms",
        6,
        "SELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms - upstream_ms) AS overhead "
        f"{WHERE} AND status = 'ok' AND upstream_ms IS NOT NULL",
    ),
    (
        "Spend by tenant",
        "timeseries",
        "currencyUSD",
        12,
        f"SELECT {BUCKET}, (SELECT name FROM tenants t WHERE t.id = tenant_id) AS metric, "
        f"sum(cost_usd)::float AS spend {WHERE} GROUP BY 1, 2 ORDER BY 1",
    ),
    (
        "Spend by model",
        "timeseries",
        "currencyUSD",
        12,
        f"SELECT {BUCKET}, model_used AS metric, sum(cost_usd)::float AS spend {WHERE} "
        "AND model_used IS NOT NULL GROUP BY 1, 2 ORDER BY 1",
    ),
    (
        "Latency percentiles",
        "timeseries",
        "ms",
        12,
        f"SELECT {BUCKET}, percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50, "
        "percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95, "
        f"percentile_cont(0.99) WITHIN GROUP (ORDER BY latency_ms) AS p99 {WHERE} "
        "AND status = 'ok' GROUP BY 1 ORDER BY 1",
    ),
    (
        "Requests by outcome",
        "timeseries",
        "short",
        12,
        f"SELECT {BUCKET}, status AS metric, count(*) AS requests {WHERE} GROUP BY 1, 2 ORDER BY 1",
    ),
    (
        "Cache hit rate",
        "timeseries",
        "percentunit",
        12,
        f"SELECT {BUCKET}, avg((cache_status = 'hit')::int)::float AS hit_rate {WHERE} "
        "AND cache_status IN ('hit', 'miss') GROUP BY 1 ORDER BY 1",
    ),
    (
        "Frustration rate (messages that ask again)",
        "timeseries",
        "percentunit",
        12,
        f"SELECT {BUCKET}, avg((EXISTS (SELECT 1 FROM turn_signals s WHERE s.trace_id = requests.trace_id))"
        f"::int)::float AS frustration {WHERE} AND session_id IS NOT NULL GROUP BY 1 ORDER BY 1",
    ),
    (
        "Interventions by type and outcome",
        "timeseries",
        "short",
        12,
        f"SELECT {BUCKET}, type || ', ' || coalesce(outcome, 'no reply yet') AS metric, "
        "count(*) AS interventions FROM interventions WHERE $__timeFilter(created_at) "
        "GROUP BY 1, 2 ORDER BY 1",
    ),
    (
        "Extra cost of interventions",
        "timeseries",
        "currencyUSD",
        12,
        f"SELECT {BUCKET}, type AS metric, sum(extra_cost_usd)::float AS extra FROM interventions "
        "WHERE $__timeFilter(created_at) GROUP BY 1, 2 ORDER BY 1",
    ),
]


def build() -> dict:
    panels, x, y = [], 0, 0
    for i, (title, kind, unit, width, query) in enumerate(PANELS, 1):
        height = 4 if kind == "stat" else 8
        if x + width > 24:
            x, y = 0, y + panels[-1]["gridPos"]["h"]
        panels.append(
            {
                "id": i,
                "title": title,
                "type": kind,
                "datasource": SOURCE,
                "gridPos": {"x": x, "y": y, "w": width, "h": height},
                "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
                "targets": [
                    {
                        "refId": "A",
                        "datasource": SOURCE,
                        "rawQuery": True,
                        "editorMode": "code",
                        "format": "time_series" if kind == "timeseries" else "table",
                        "rawSql": query,
                    }
                ],
            }
        )
        x += width
    return {
        "uid": "llm-gateway",
        "title": "LLM Gateway",
        "schemaVersion": 41,
        "refresh": "10s",
        "time": {"from": "now-1h", "to": "now"},
        "panels": panels,
    }


if __name__ == "__main__":
    OUT.write_text(json.dumps(build(), indent=2) + "\n")
