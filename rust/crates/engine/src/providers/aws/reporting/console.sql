SELECT recipientaccountid,
       CAST(max(eventtime) AS varchar) AS last_console_login,
       CAST(count(*) AS varchar) AS console_login_count_90d
FROM {source}
WHERE recipientaccountid IN ({accounts})
  AND eventtime >= current_timestamp - interval '90' day
  AND eventsource = 'signin.amazonaws.com'
  AND eventname = 'ConsoleLogin'
GROUP BY recipientaccountid
