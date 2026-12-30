-- The whole usage history as one JSON document, for the energy-feed service
-- (feed.ts). Account and meter numbers are summed away on purpose: the reader
-- is an assistant that has no use for them.
--
-- Rows are arrays rather than objects to keep years of hourly data small:
--   daily:   [date, kwh]
--   hourly:  [date, hour_start, kwh, billed_cost_usd, rd1_energy_usd]
--   billing: [period_start, period_end, kwh, amount_usd, {plan: modelled_usd}]
-- apps/hermes/bridge/energy.py reads this shape.
WITH billed AS (
  SELECT local_date, hour_start,
         sum(kwh) AS kwh,
         -- NULL, not a partial sum, until every tier of the hour has a bill.
         CASE WHEN count(cost_usd) = count(*) THEN sum(cost_usd) END AS cost_usd
    FROM hourly_usage_cost
   GROUP BY 1, 2
), rd1 AS (
  SELECT local_date, hour_start, sum(energy_cost_usd) AS cost_usd
    FROM hourly_usage_priced
   WHERE plan = 'RD1'
   GROUP BY 1, 2
), hourly AS (
  SELECT b.local_date, b.hour_start,
         round(b.kwh::numeric, 3) AS kwh,
         round(b.cost_usd::numeric, 4) AS billed_usd,
         round(r.cost_usd::numeric, 4) AS rd1_usd
    FROM billed b
    LEFT JOIN rd1 r USING (local_date, hour_start)
), daily AS (
  SELECT local_date, round(sum(kwh)::numeric, 3) AS kwh
    FROM daily_usage
   GROUP BY 1
), modelled AS (
  SELECT period_start, period_end, plan, round(sum(total_usd)::numeric, 2) AS usd
    FROM bill_estimate
   GROUP BY 1, 2, 3
), billing AS (
  SELECT period_start, period_end,
         round(sum(kwh)::numeric, 3) AS kwh,
         round(sum(amount_usd)::numeric, 2) AS amount_usd
    FROM billing_period
   GROUP BY 1, 2
)
SELECT json_build_object(
  'generated_at', to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
  'daily', (
    SELECT coalesce(json_agg(json_build_array(local_date, kwh) ORDER BY local_date), '[]')
      FROM daily
  ),
  'hourly', (
    SELECT coalesce(json_agg(json_build_array(local_date, hour_start, kwh, billed_usd, rd1_usd)
                             ORDER BY local_date, hour_start), '[]')
      FROM hourly
  ),
  'billing', (
    SELECT coalesce(json_agg(json_build_array(
             b.period_start, b.period_end, b.kwh, b.amount_usd,
             (SELECT coalesce(json_object_agg(m.plan, m.usd), '{}')
                FROM modelled m
               WHERE m.period_start = b.period_start AND m.period_end = b.period_end)
           ) ORDER BY b.period_start, b.period_end), '[]')
      FROM billing b
  )
);
