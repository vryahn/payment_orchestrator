-- Counts for the last 30 UTC calendar days. Controlled release checks are excluded.
WITH totals AS (
    SELECT
        COALESCE(SUM(n) FILTER (WHERE event='case_view'),0) AS case_views,
        COALESCE(SUM(n) FILTER (WHERE event='demo_open' AND action='case'),0) AS opens_from_case,
        COALESCE(SUM(n) FILTER (WHERE event='journey_step' AND action='first_scenario'),0) AS first_scenario,
        COALESCE(SUM(n) FILTER (WHERE event='journey_step' AND action='first_exit'),0) AS first_exit,
        COALESCE(SUM(n) FILTER (WHERE event='demo_open' AND action='direct'),0) AS direct_opens
    FROM funnel WHERE sample='traffic' AND day BETWEEN date('now','-29 days') AND date('now')
)
SELECT *,
    ROUND(100.0*first_scenario/NULLIF(opens_from_case,0),1) AS scenario_pct_of_case_opens,
    ROUND(100.0*first_exit/NULLIF(first_scenario,0),1) AS exit_pct_of_completed
FROM totals;
