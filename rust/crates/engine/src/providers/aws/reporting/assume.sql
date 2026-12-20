SELECT recipientaccountid,
       json_extract_scalar(requestparameters, '$.roleArn') AS role_arn,
       useragent AS user_agent,
       CAST(max(eventtime) AS varchar) AS last_event_time,
       CAST(count(*) AS varchar) AS event_count
FROM {source}
WHERE recipientaccountid IN ({accounts})
  AND eventtime >= current_timestamp - interval '90' day
  AND eventsource = 'sts.amazonaws.com'
  AND eventname = 'AssumeRole'
GROUP BY recipientaccountid,
         json_extract_scalar(requestparameters, '$.roleArn'),
         useragent
