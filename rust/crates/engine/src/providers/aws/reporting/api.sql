SELECT recipientaccountid,
       CAST(max(eventtime) AS varchar) AS last_meaningful_api_call,
       CAST(count(*) AS varchar) AS meaningful_api_call_count_90d
FROM {source}
WHERE recipientaccountid IN ({accounts})
  AND eventtime >= current_timestamp - interval '90' day
  AND eventsource NOT IN ('signin.amazonaws.com', 'sts.amazonaws.com')
  AND eventname <> 'GetCallerIdentity'
  AND (lower(CAST(readonly AS varchar)) = 'false'
       OR (readonly IS NULL
           AND NOT (lower(eventname) LIKE 'describe%'
                    OR lower(eventname) LIKE 'list%'
                    OR lower(eventname) LIKE 'get%')))
GROUP BY recipientaccountid
