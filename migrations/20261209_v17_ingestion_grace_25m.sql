-- MANUAL-ONLY MIGRATION. Do not execute automatically.
-- Aligns the V1.7 ingestion-receipt grace with PR #130.
-- Only the two interval literals below differ from the established function body.

CREATE OR REPLACE FUNCTION amt_engine_v17.validate_live_session_inputs_fixture(p_session_date date, p_price_records jsonb, p_oi_records jsonb, p_cutoff_at timestamp with time zone)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
AS $function$
DECLARE
 v_start timestamptz;
 v_end timestamptz;
 v_reasons text[]:=ARRAY[]::text[];
 v_price_count int:=0; v_oi_count int:=0;
 v_price_distinct int:=0; v_oi_distinct int:=0;
 v_price_invalid int:=0; v_oi_invalid int:=0;
 v_price_late int:=0; v_oi_late int:=0;
 v_price_missing int:=0; v_oi_missing int:=0;
 v_price_dupes int:=0; v_oi_dupes int:=0;
 v_unmatched int:=0;
BEGIN
 IF p_session_date IS NULL OR p_cutoff_at IS NULL THEN
  RAISE EXCEPTION 'Session date and cutoff are required';
 END IF;
 IF jsonb_typeof(p_price_records)<>'array' OR jsonb_typeof(p_oi_records)<>'array' THEN
  RAISE EXCEPTION 'Price and OI records must both be JSON arrays';
 END IF;
 v_start:=((p_session_date::timestamp+time '05:30') AT TIME ZONE 'Asia/Kolkata');
 v_end:=v_start+interval '24 hours';

 SELECT count(*) INTO v_price_count FROM jsonb_array_elements(p_price_records);
 SELECT count(*) INTO v_oi_count FROM jsonb_array_elements(p_oi_records);

 SELECT count(DISTINCT canonical_open),count(*) FILTER(WHERE invalid)
 INTO v_price_distinct,v_price_invalid
 FROM (
  SELECT amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN') canonical_open,
   (r.open IS NULL OR r.high IS NULL OR r.low IS NULL OR r.close IS NULL
    OR r.low<0 OR r.high<r.low OR r.open<r.low OR r.open>r.high
    OR r.close<r.low OR r.close>r.high
    OR r.source_available_at IS NULL OR r.ingested_at IS NULL) invalid
  FROM jsonb_to_recordset(p_price_records) AS r(
   timestamp timestamptz,open numeric,high numeric,low numeric,close numeric,
   source_available_at timestamptz,ingested_at timestamptz)
 ) x;
 SELECT count(DISTINCT canonical_open),count(*) FILTER(WHERE invalid)
 INTO v_oi_distinct,v_oi_invalid
 FROM (
  SELECT amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN') canonical_open,
   (r.open IS NULL OR r.high IS NULL OR r.low IS NULL OR r.close IS NULL
    OR r.low<0 OR r.high<r.low OR r.open<r.low OR r.open>r.high
    OR r.close<r.low OR r.close>r.high
    OR r.source_available_at IS NULL OR r.ingested_at IS NULL) invalid
  FROM jsonb_to_recordset(p_oi_records) AS r(
   timestamp timestamptz,open numeric,high numeric,low numeric,close numeric,
   source_available_at timestamptz,ingested_at timestamptz)
 ) x;

 SELECT count(*) INTO v_price_dupes FROM (
  SELECT amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN') t
  FROM jsonb_to_recordset(p_price_records) AS r(timestamp timestamptz)
  GROUP BY 1 HAVING count(*)>1
 ) d;
 SELECT count(*) INTO v_oi_dupes FROM (
  SELECT amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN') t
  FROM jsonb_to_recordset(p_oi_records) AS r(timestamp timestamptz)
  GROUP BY 1 HAVING count(*)>1
 ) d;

 -- Closed-candle boundary remains strict. Source availability has no grace;
 -- ingestion receipt alone may arrive up to 10 minutes after session cutoff.
 SELECT count(*) INTO v_price_late FROM jsonb_to_recordset(p_price_records) AS r(
  timestamp timestamptz,source_available_at timestamptz,ingested_at timestamptz)
 WHERE r.timestamp+interval '30 minutes'<=p_cutoff_at
  AND (r.source_available_at>p_cutoff_at
       OR r.ingested_at>p_cutoff_at+interval '25 minutes');
 SELECT count(*) INTO v_oi_late FROM jsonb_to_recordset(p_oi_records) AS r(
  timestamp timestamptz,source_available_at timestamptz,ingested_at timestamptz)
 WHERE r.timestamp+interval '30 minutes'<=p_cutoff_at
  AND (r.source_available_at>p_cutoff_at
       OR r.ingested_at>p_cutoff_at+interval '25 minutes');

 SELECT count(*) INTO v_price_missing FROM generate_series(0,47) g(i)
 WHERE NOT EXISTS(SELECT 1 FROM jsonb_to_recordset(p_price_records) AS r(timestamp timestamptz)
  WHERE amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')=v_start+g.i*interval '30 minutes');
 SELECT count(*) INTO v_oi_missing FROM generate_series(0,47) g(i)
 WHERE NOT EXISTS(SELECT 1 FROM jsonb_to_recordset(p_oi_records) AS r(timestamp timestamptz)
  WHERE amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')=v_start+g.i*interval '30 minutes');

 SELECT count(*) INTO v_unmatched FROM (
  SELECT t FROM (
   SELECT amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN') t
   FROM jsonb_to_recordset(p_price_records) AS r(timestamp timestamptz)
   UNION
   SELECT amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN') t
   FROM jsonb_to_recordset(p_oi_records) AS r(timestamp timestamptz)
  ) slots
  WHERE (SELECT count(*) FROM jsonb_to_recordset(p_price_records) AS r(timestamp timestamptz)
    WHERE amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')=slots.t)
   <> (SELECT count(*) FROM jsonb_to_recordset(p_oi_records) AS r(timestamp timestamptz)
    WHERE amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')=slots.t)
 ) q;

 IF v_price_count<>48 OR v_price_distinct<>48 OR v_price_missing>0 OR v_price_dupes>0 THEN
  v_reasons:=array_append(v_reasons,'PRICE_SERIES_NOT_EXACTLY_48_UNIQUE_SESSION_INTERVALS');
 END IF;
 IF v_oi_count<>48 OR v_oi_distinct<>48 OR v_oi_missing>0 OR v_oi_dupes>0 THEN
  v_reasons:=array_append(v_reasons,'OI_SERIES_NOT_EXACTLY_48_UNIQUE_SESSION_INTERVALS');
 END IF;
 IF v_price_invalid>0 THEN v_reasons:=array_append(v_reasons,'INVALID_PRICE_OHLC_OR_RECEIPT_METADATA'); END IF;
 IF v_oi_invalid>0 THEN v_reasons:=array_append(v_reasons,'INVALID_OI_OHLC_OR_RECEIPT_METADATA'); END IF;
 IF v_price_late>0 THEN v_reasons:=array_append(v_reasons,'LATE_PRICE_RECORDS_PRESENT'); END IF;
 IF v_oi_late>0 THEN v_reasons:=array_append(v_reasons,'LATE_OI_RECORDS_PRESENT'); END IF;
 IF v_unmatched>0 THEN v_reasons:=array_append(v_reasons,'PRICE_OI_INTERVALS_NOT_PAIRED'); END IF;
 IF EXISTS(SELECT 1 FROM jsonb_to_recordset(p_price_records) AS r(timestamp timestamptz)
  WHERE amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')<v_start
   OR amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')>=v_end)
 OR EXISTS(SELECT 1 FROM jsonb_to_recordset(p_oi_records) AS r(timestamp timestamptz)
  WHERE amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')<v_start
   OR amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')>=v_end) THEN
  v_reasons:=array_append(v_reasons,'OUT_OF_SESSION_INTERVAL_PRESENT');
 END IF;
 IF EXISTS(SELECT 1 FROM jsonb_to_recordset(p_price_records) AS r(timestamp timestamptz)
  WHERE extract(epoch FROM (amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')-v_start))::bigint%1800<>0)
 OR EXISTS(SELECT 1 FROM jsonb_to_recordset(p_oi_records) AS r(timestamp timestamptz)
  WHERE extract(epoch FROM (amt_engine_v17.canonical_open_time(r.timestamp,'30m','OPEN')-v_start))::bigint%1800<>0) THEN
  v_reasons:=array_append(v_reasons,'OFF_GRID_INTERVAL_PRESENT');
 END IF;
 RETURN jsonb_build_object('session_date',p_session_date,'session_start',v_start,'session_end_exclusive',v_end,
  'cutoff_at',p_cutoff_at,'price_records',v_price_count,'oi_records',v_oi_count,
  'price_distinct_intervals',v_price_distinct,'oi_distinct_intervals',v_oi_distinct,
  'price_missing_intervals',v_price_missing,'oi_missing_intervals',v_oi_missing,
  'price_duplicate_intervals',v_price_dupes,'oi_duplicate_intervals',v_oi_dupes,
  'price_invalid_records',v_price_invalid,'oi_invalid_records',v_oi_invalid,
  'late_price_records',v_price_late,'late_oi_records',v_oi_late,
  'unpaired_interval_count',v_unmatched,'is_valid',cardinality(v_reasons)=0,'reasons',to_jsonb(v_reasons),
  'interpretation','PRICE_AND_OI_INPUT_INTEGRITY_ONLY_NOT_A_DIRECTIONAL_SIGNAL','persisted',false);
END;
$function$

