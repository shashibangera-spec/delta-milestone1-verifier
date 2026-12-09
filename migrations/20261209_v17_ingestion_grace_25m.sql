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
$function$;

-- Additional V1.7 ingestion-receipt guards aligned to the same 25-minute policy.
-- Each function body below is copied verbatim from the verified existing baseline;
-- only occurrences of interval '10 minutes' are changed to interval '25 minutes'.

CREATE OR REPLACE FUNCTION amt_engine_v17.assert_full_bundle_source_audit_v2(p_bundle jsonb)
 RETURNS void
 LANGUAGE plpgsql
 STABLE
 SET search_path TO 'pg_catalog', 'amt_engine_v17'
AS $function$
DECLARE p jsonb:=p_bundle->'profile'; b jsonb:=p_bundle->'boundary_snapshot'; a jsonb:=p_bundle->'source_audit'; pia jsonb:=p_bundle->'price_input_audit'; oia jsonb:=p_bundle->'oi_input_audit'; oi jsonb:=p_bundle->'oi_context'; v_cutoff timestamptz; v_date date; v_start timestamptz; v_price_count int; v_oi_count int; v_oi_input_count int; v_oi_available boolean;
BEGIN
 IF jsonb_typeof(p)<>'object' OR jsonb_typeof(a)<>'array' OR jsonb_typeof(pia)<>'array' OR jsonb_array_length(pia)<>48 OR jsonb_typeof(oia)<>'array' OR jsonb_typeof(oi)<>'object' THEN RAISE EXCEPTION 'Source audit contract: profile, audit arrays, 48 PRICE receipts and OI context required'; END IF;
 v_cutoff:=NULLIF(p->>'cutoff_at','')::timestamptz; v_date:=(p->>'session_date')::date;
 IF v_cutoff IS NULL OR v_date IS NULL THEN RAISE EXCEPTION 'Source audit contract: date and cutoff required'; END IF;
 v_start:=((v_date::timestamp+time '05:30') AT TIME ZONE 'Asia/Kolkata'); v_oi_available:=COALESCE(oi->>'context_state','UNAVAILABLE')<>'UNAVAILABLE';
 IF jsonb_array_length(a)<48 OR jsonb_array_length(a)>96 THEN RAISE EXCEPTION 'Source audit contract: expected 48 PRICE and zero to 48 OI rows'; END IF;
 SELECT count(*) INTO v_price_count FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE';
 SELECT count(*) INTO v_oi_count FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI'; v_oi_input_count:=jsonb_array_length(oia);
 IF v_price_count<>48 OR v_oi_count<>v_oi_input_count OR v_oi_input_count>48 THEN RAISE EXCEPTION 'Source audit contract: audit counts do not match input receipts'; END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'source' IS DISTINCT FROM p->>'source' OR x->>'resolution'<>'30m' OR x->>'timestamp_convention'<>'OPEN' OR NULLIF(x->>'source_candle_time','') IS NULL OR NULLIF(x->>'canonical_open_time','') IS NULL OR NULLIF(x->>'source_available_at','') IS NULL OR NULLIF(x->>'ingested_at','') IS NULL OR (x->>'source_available_at')::timestamptz>v_cutoff OR (x->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes' OR (x->>'canonical_open_time')::timestamptz<>(x->>'source_candle_time')::timestamptz OR (x->>'canonical_open_time')::timestamptz<v_start OR (x->>'canonical_open_time')::timestamptz>=v_start+interval '24 hours' OR extract(epoch FROM ((x->>'canonical_open_time')::timestamptz-v_start))::bigint%1800<>0 OR (x->>'series_type'='PRICE' AND (x->>'symbol' IS DISTINCT FROM p->>'symbol' OR x->>'validation_status'<>'VALID')) OR (x->>'series_type'='OI' AND (x->>'symbol' IS DISTINCT FROM ('OI:' || (p->>'symbol')) OR x->>'validation_status' NOT IN ('VALID','QUARANTINED','INVALID'))) OR x->>'series_type' NOT IN ('PRICE','OI')) THEN RAISE EXCEPTION 'Source audit contract: malformed identity, timestamp, status or late receipt'; END IF;
 IF (SELECT count(DISTINCT (x->>'canonical_open_time')::timestamptz) FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE')<>48 OR (SELECT count(DISTINCT (x->>'canonical_open_time')::timestamptz) FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI')<>v_oi_count THEN RAISE EXCEPTION 'Source audit contract: duplicate canonical intervals'; END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(pia) y WHERE y->>'validation_status'<>'VALID' OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE' AND NULLIF(x->>'source_candle_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_candle_time','')::timestamptz AND NULLIF(x->>'canonical_open_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'canonical_open_time','')::timestamptz AND NULLIF(x->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_available_at','')::timestamptz AND NULLIF(x->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'ingested_at','')::timestamptz AND x->>'validation_status'=y->>'validation_status')) OR EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE' AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(pia) y WHERE NULLIF(x->>'source_candle_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_candle_time','')::timestamptz AND NULLIF(x->>'canonical_open_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'canonical_open_time','')::timestamptz AND NULLIF(x->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_available_at','')::timestamptz AND NULLIF(x->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'ingested_at','')::timestamptz AND x->>'validation_status'=y->>'validation_status')) THEN RAISE EXCEPTION 'Source audit contract: PRICE audit does not exactly match calculation receipts'; END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(p_bundle->'developing_snapshots') s WHERE s->>'source' IS DISTINCT FROM p->>'source' OR s->>'symbol' IS DISTINCT FROM p->>'symbol' OR NULLIF(s->>'candle_open','') IS NULL OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE' AND (x->>'canonical_open_time')::timestamptz=(s->>'candle_open')::timestamptz AND NULLIF(x->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(s->>'source_available_at','')::timestamptz AND NULLIF(x->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(s->>'ingested_at','')::timestamptz)) OR EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE' AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(p_bundle->'developing_snapshots') s WHERE (s->>'candle_open')::timestamptz=(x->>'canonical_open_time')::timestamptz AND NULLIF(s->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(x->>'source_available_at','')::timestamptz AND NULLIF(s->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(x->>'ingested_at','')::timestamptz)) THEN RAISE EXCEPTION 'Source audit contract: PRICE receipts do not map one-to-one to developing snapshots'; END IF;
 IF NOT EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE' AND (x->>'canonical_open_time')::timestamptz=(b->>'last_valid_completed_candle_open')::timestamptz AND NULLIF(x->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(b->>'source_available_at','')::timestamptz AND NULLIF(x->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(b->>'ingested_at','')::timestamptz) THEN RAISE EXCEPTION 'Source audit contract: boundary receipt does not match final PRICE candle'; END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(oia) y WHERE NULLIF(y->>'source_candle_time','') IS NULL OR NULLIF(y->>'canonical_open_time','') IS NULL OR NULLIF(y->>'source_available_at','') IS NULL OR NULLIF(y->>'ingested_at','') IS NULL OR (y->>'source_available_at')::timestamptz>v_cutoff OR (y->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes' OR NOT EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI' AND NULLIF(x->>'source_candle_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_candle_time','')::timestamptz AND NULLIF(x->>'canonical_open_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'canonical_open_time','')::timestamptz AND NULLIF(x->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_available_at','')::timestamptz AND NULLIF(x->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'ingested_at','')::timestamptz)) OR EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI' AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(oia) y WHERE NULLIF(x->>'source_candle_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_candle_time','')::timestamptz AND NULLIF(x->>'canonical_open_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'canonical_open_time','')::timestamptz AND NULLIF(x->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_available_at','')::timestamptz AND NULLIF(x->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'ingested_at','')::timestamptz)) THEN RAISE EXCEPTION 'Source audit contract: OI audit does not exactly match supplied OI receipts'; END IF;
 IF v_oi_available AND (v_oi_count<>48 OR v_oi_input_count<>48 OR EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI' AND x->>'validation_status'<>'VALID') OR EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE' AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(a) y WHERE y->>'series_type'='OI' AND NULLIF(y->>'canonical_open_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(x->>'canonical_open_time','')::timestamptz))) THEN RAISE EXCEPTION 'Source audit contract: available OI context requires 48 paired VALID OI receipts'; END IF;
END; $function$
;

CREATE OR REPLACE FUNCTION amt_engine_v17.build_boundary_snapshot_fixture(p_session_date date, p_cutoff_at timestamp with time zone, p_records jsonb)
 RETURNS jsonb
 LANGUAGE plpgsql
 STABLE
AS $function$
DECLARE
 v_boundary timestamptz;
 v_last record;
 v_excluded_late integer:=0;
 v_not_completed integer:=0;
 v_status text;
BEGIN
 IF p_session_date IS NULL OR p_cutoff_at IS NULL THEN
  RAISE EXCEPTION 'Session date and explicit cutoff timestamp are required';
 END IF;
 IF p_records IS NULL OR jsonb_typeof(p_records)<>'array' THEN
  RAISE EXCEPTION 'Boundary source records must be a JSON array';
 END IF;
 v_boundary:=((p_session_date::timestamp+time '05:30') AT TIME ZONE 'Asia/Kolkata')+interval '24 hours';
 IF p_cutoff_at>v_boundary THEN
  RAISE EXCEPTION 'Cutoff cannot be later than the fixed session boundary';
 END IF;
 IF EXISTS (
  SELECT 1 FROM jsonb_to_recordset(p_records) AS r(
   candle_id text,candle_open timestamptz,candle_close timestamptz,
   source_available_at timestamptz,ingested_at timestamptz,is_valid boolean)
  WHERE candle_id IS NULL OR candle_open IS NULL OR candle_close IS NULL
   OR source_available_at IS NULL OR ingested_at IS NULL OR is_valid IS NULL
   OR candle_close<>candle_open+interval '30 minutes'
 ) THEN
  RAISE EXCEPTION 'Boundary records require identity, timestamps, validity and exact 30m interval';
 END IF;
 -- Source availability remains strict at cutoff; only ingestion receipt gets 10 minutes.
 SELECT count(*) INTO v_excluded_late
 FROM jsonb_to_recordset(p_records) AS r(
  candle_id text,candle_open timestamptz,candle_close timestamptz,
  source_available_at timestamptz,ingested_at timestamptz,is_valid boolean)
 WHERE r.candle_close<=p_cutoff_at
  AND (r.source_available_at>p_cutoff_at
       OR r.ingested_at>p_cutoff_at+interval '25 minutes');
 SELECT count(*) INTO v_not_completed
 FROM jsonb_to_recordset(p_records) AS r(
  candle_id text,candle_open timestamptz,candle_close timestamptz,
  source_available_at timestamptz,ingested_at timestamptz,is_valid boolean)
 WHERE r.candle_close>p_cutoff_at AND r.candle_close<=v_boundary;
 SELECT r.candle_id,r.candle_open,r.candle_close,
  r.source_available_at,r.ingested_at,r.is_valid
 INTO v_last
 FROM jsonb_to_recordset(p_records) AS r(
  candle_id text,candle_open timestamptz,candle_close timestamptz,
  source_available_at timestamptz,ingested_at timestamptz,is_valid boolean)
 WHERE r.is_valid IS TRUE
  AND r.candle_close<=v_boundary
  AND r.candle_close<=p_cutoff_at
  AND r.source_available_at<=p_cutoff_at
  AND r.ingested_at<=p_cutoff_at+interval '25 minutes'
 ORDER BY r.candle_close DESC,r.candle_id
 LIMIT 1;
 v_status:=CASE WHEN v_last.candle_close=v_boundary THEN 'COMPLETE' ELSE 'INCOMPLETE' END;
 RETURN jsonb_build_object(
  'session_date',p_session_date,'scheduled_boundary',v_boundary,'cutoff_at',p_cutoff_at,
  'last_valid_candle_id',v_last.candle_id,
  'last_valid_completed_candle_open',v_last.candle_open,
  'last_valid_completed_candle_close',v_last.candle_close,
  'source_available_at',v_last.source_available_at,'ingested_at',v_last.ingested_at,
  'session_status',v_status,'late_records_excluded',v_excluded_late,
  'records_not_yet_completed_at_cutoff',v_not_completed,
  'late_arrivals_can_rewrite_snapshot',false,'persisted',false
 );
END;
$function$
;

CREATE OR REPLACE FUNCTION amt_engine_v17.persist_full_session_bundle_internal(p_bundle jsonb, p_test_mode boolean DEFAULT false)
 RETURNS uuid
 LANGUAGE plpgsql
AS $function$
DECLARE
 p jsonb; v_profile_id uuid; v_method text; v_convention text;
 v_expected int; v_observed int; v_distinct int;
 v_item jsonb; v_event_ids uuid[]:=ARRAY[]::uuid[];
 v_event_id uuid; v_opposite uuid; v_previous uuid; v_row_count int:=0;
 v_snapshot_count int:=0; v_atr_count int:=0; v_event_count int:=0; v_wick_count int:=0;
 v_boundary jsonb; v_oi jsonb; v_cutoff timestamptz;
BEGIN
 IF p_bundle IS NULL OR jsonb_typeof(p_bundle)<>'object' OR
    jsonb_typeof(p_bundle->'profile')<>'object' OR
    jsonb_typeof(p_bundle->'rows')<>'array' OR
    jsonb_typeof(p_bundle->'developing_snapshots')<>'array' OR
    jsonb_typeof(p_bundle->'atr_observations')<>'array' OR
    jsonb_typeof(p_bundle->'events')<>'array' OR
    jsonb_typeof(p_bundle->'wick_observations')<>'array' OR
    jsonb_typeof(p_bundle->'boundary_snapshot')<>'object' OR
    jsonb_typeof(p_bundle->'oi_context')<>'object' THEN
   RAISE EXCEPTION 'Full bundle requires profile, rows, snapshots, ATR, events, wicks, boundary and OI objects';
 END IF;
 p:=p_bundle->'profile'; v_method:=p->>'method_version';
 SELECT source_timestamp_convention INTO v_convention FROM amt_engine_v17.method_config WHERE method_version=v_method;
 IF NOT FOUND THEN RAISE EXCEPTION 'Unknown method version'; END IF;
 IF p_test_mode IS DISTINCT FROM true AND v_convention NOT IN ('OPEN','CLOSE') THEN
   RAISE EXCEPTION 'Writer blocked: source timestamp convention is not verified';
 END IF;
 IF p_test_mode IS TRUE AND COALESCE(p->>'symbol','') NOT LIKE 'TEST\_%' ESCAPE '\' THEN
   RAISE EXCEPTION 'Test mode is restricted to TEST_ symbols';
 END IF;
 v_expected:=COALESCE((p->>'expected_bars')::int,0);
 v_observed:=COALESCE((p->>'observed_bars')::int,0);
 v_distinct:=COALESCE((p->>'distinct_slots')::int,0);
 IF v_expected<>48 OR v_observed<>48 OR v_distinct<>48 OR
    COALESCE((p->>'missing_slots')::int,-1)<>0 OR
    COALESCE((p->>'duplicate_slots')::int,-1)<>0 OR
    COALESCE((p->>'invalid_slots')::int,-1)<>0 OR
    COALESCE((p->>'out_of_session_count')::int,-1)<>0 OR
    COALESCE((p->>'is_complete')::boolean,false) IS NOT TRUE OR
    p->>'profile_status'<>'COMPLETE' THEN
   RAISE EXCEPTION 'Writer guard: only fully validated 48-candle COMPLETE profiles may be persisted';
 END IF;
 IF (p->>'scheduled_boundary') IS NULL OR (p->>'cutoff_at') IS NULL OR
    (p->>'cutoff_at')::timestamptz>(p->>'scheduled_boundary')::timestamptz THEN
   RAISE EXCEPTION 'Writer guard: explicit cutoff at or before boundary required';
 END IF;
 v_cutoff:=(p->>'cutoff_at')::timestamptz;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(p_bundle->'developing_snapshots') x
   WHERE NULLIF(x->>'source_available_at','') IS NULL OR NULLIF(x->>'ingested_at','') IS NULL
      OR (x->>'source_available_at')::timestamptz>v_cutoff OR (x->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes') THEN
   RAISE EXCEPTION 'Writer guard: every PRICE snapshot must have source and ingestion receipts at or before cutoff';
 END IF;
 IF (p->>'session_date')::date >= (now() AT TIME ZONE 'Asia/Kolkata')::date THEN
   RAISE EXCEPTION 'Writer guard: session must be closed before persistence';
 END IF;
 IF jsonb_array_length(p_bundle->'rows')=0 THEN RAISE EXCEPTION 'Profile must include TPO rows'; END IF;

 v_boundary:=p_bundle->'boundary_snapshot';
 IF NULLIF(v_boundary->>'source_available_at','') IS NULL OR NULLIF(v_boundary->>'ingested_at','') IS NULL
    OR (v_boundary->>'source_available_at')::timestamptz>v_cutoff OR (v_boundary->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes' THEN
   RAISE EXCEPTION 'Writer guard: boundary PRICE receipts must be known and at or before cutoff';
 END IF;
 IF (v_boundary->>'session_date')::date<>(p->>'session_date')::date OR
    (v_boundary->>'scheduled_boundary')::timestamptz<>(p->>'scheduled_boundary')::timestamptz OR
    (v_boundary->>'cutoff_at')::timestamptz>(p->>'scheduled_boundary')::timestamptz OR
    v_boundary->>'session_status'<>'COMPLETE' THEN
   RAISE EXCEPTION 'Boundary snapshot does not certify this closed session';
 END IF;
 v_oi:=p_bundle->'oi_context';
 IF COALESCE(v_oi->>'context_state','UNAVAILABLE') NOT IN ('EXPANSION','CONTRACTION','UNCHANGED','UNAVAILABLE') THEN
   RAISE EXCEPTION 'Invalid OI context state';
 END IF;

 INSERT INTO amt_engine_v17.session_profiles(
  session_date,method_version,symbol,source,expected_bars,observed_bars,distinct_slots,
  missing_slots,duplicate_slots,invalid_slots,out_of_session_count,is_complete,profile_status,
  reference_profile_id,reference_status,first_candle_open,last_candle_open,total_tpos,
  poc_row_index,poc_lower,poc_upper,poc_tpo_count,vah_row_index,vah_lower,vah_upper,
  val_row_index,val_lower,val_upper,value_area_tpos,target_tpos,overshoot_tpos,overshoot_pct,
  scheduled_boundary,cutoff_at
 ) VALUES (
  (p->>'session_date')::date,v_method,p->>'symbol',p->>'source',48,48,48,0,0,0,0,true,'COMPLETE',
  NULLIF(p->>'reference_profile_id','')::uuid,COALESCE(p->>'reference_status','NO_VALID_REFERENCE_PROFILE'),
  NULLIF(p->>'first_candle_open','')::timestamptz,NULLIF(p->>'last_candle_open','')::timestamptz,
  COALESCE((p->>'total_tpos')::int,0),NULLIF(p->>'poc_row_index','')::bigint,
  NULLIF(p->>'poc_lower','')::numeric,NULLIF(p->>'poc_upper','')::numeric,
  NULLIF(p->>'poc_tpo_count','')::int,NULLIF(p->>'vah_row_index','')::bigint,
  NULLIF(p->>'vah_lower','')::numeric,NULLIF(p->>'vah_upper','')::numeric,
  NULLIF(p->>'val_row_index','')::bigint,NULLIF(p->>'val_lower','')::numeric,
  NULLIF(p->>'val_upper','')::numeric,NULLIF(p->>'value_area_tpos','')::int,
  NULLIF(p->>'target_tpos','')::numeric,NULLIF(p->>'overshoot_tpos','')::int,
  NULLIF(p->>'overshoot_pct','')::numeric,(p->>'scheduled_boundary')::timestamptz,
  (p->>'cutoff_at')::timestamptz
 ) RETURNING profile_id INTO v_profile_id;

 FOR v_item IN SELECT value FROM jsonb_array_elements(p_bundle->'rows') LOOP
  INSERT INTO amt_engine_v17.tpo_rows(profile_id,row_index,row_lower,row_upper,tpo_count,is_poc,is_value_area)
  VALUES(v_profile_id,(v_item->>'row_index')::bigint,(v_item->>'row_lower')::numeric,
   (v_item->>'row_upper')::numeric,(v_item->>'tpo_count')::int,
   COALESCE((v_item->>'is_poc')::boolean,false),COALESCE((v_item->>'is_value_area')::boolean,false));
  v_row_count:=v_row_count+1;
 END LOOP;

 FOR v_item IN SELECT value FROM jsonb_array_elements(p_bundle->'developing_snapshots') LOOP
  INSERT INTO amt_engine_v17.developing_snapshots(
   profile_id,session_date,expected_interval_open,candle_open,candle_close,source,symbol,
   source_candle_identity,original_source_timestamp,timestamp_convention,source_available_at,ingested_at,
   method_version,reference_profile_id,reference_status,developing_tpos,developing_poc_lower,
   developing_poc_upper,developing_poc_count,developing_vah_lower,developing_vah_upper,
   developing_val_lower,developing_val_upper,developing_value_area_tpos,event_state
  ) VALUES (
   v_profile_id,(p->>'session_date')::date,(v_item->>'expected_interval_open')::timestamptz,
   (v_item->>'candle_open')::timestamptz,(v_item->>'candle_close')::timestamptz,
   v_item->>'source',v_item->>'symbol',v_item->>'source_candle_identity',
   (v_item->>'original_source_timestamp')::timestamptz,v_item->>'timestamp_convention',
   NULLIF(v_item->>'source_available_at','')::timestamptz,NULLIF(v_item->>'ingested_at','')::timestamptz,
   v_method,NULLIF(v_item->>'reference_profile_id','')::uuid,
   COALESCE(v_item->>'reference_status','NO_VALID_REFERENCE_PROFILE'),
   (v_item->>'developing_tpos')::int,NULLIF(v_item->>'developing_poc_lower','')::numeric,
   NULLIF(v_item->>'developing_poc_upper','')::numeric,NULLIF(v_item->>'developing_poc_count','')::int,
   NULLIF(v_item->>'developing_vah_lower','')::numeric,NULLIF(v_item->>'developing_vah_upper','')::numeric,
   NULLIF(v_item->>'developing_val_lower','')::numeric,NULLIF(v_item->>'developing_val_upper','')::numeric,
   NULLIF(v_item->>'developing_value_area_tpos','')::int,COALESCE(v_item->'event_state','{}'::jsonb)
  );
  v_snapshot_count:=v_snapshot_count+1;
 END LOOP;

 FOR v_item IN SELECT value FROM jsonb_array_elements(p_bundle->'atr_observations') LOOP
  INSERT INTO amt_engine_v17.atr14_observations(
   symbol,source,candle_open,true_range,atr14,pre_event_atr14,sequence_valid,reset_reason,seed_count
  ) VALUES (
   p->>'symbol',p->>'source',(v_item->>'candle_open')::timestamptz,
   NULLIF(v_item->>'true_range','')::numeric,NULLIF(v_item->>'atr14','')::numeric,
   NULLIF(v_item->>'pre_event_atr14','')::numeric,(v_item->>'sequence_valid')::boolean,
   NULLIF(v_item->>'reset_reason',''),COALESCE((v_item->>'seed_count')::int,0)
  );
  v_atr_count:=v_atr_count+1;
 END LOOP;

 -- Insert episodes first without cross-links; apply reciprocal links in a second pass.
 FOR v_item IN SELECT value FROM jsonb_array_elements(p_bundle->'events') LOOP
  v_event_id:=(v_item->>'event_id')::uuid;
  IF v_event_id=ANY(v_event_ids) THEN RAISE EXCEPTION 'Duplicate event_id in bundle'; END IF;
  v_event_ids:=array_append(v_event_ids,v_event_id);
  INSERT INTO amt_engine_v17.event_episodes(
   event_id,profile_id,session_date,method_version,direction,event_type,started_at,terminated_at,
   termination_reason,status,outcome_window_status,provisional_acceptance_at,opposite_event_id,previous_opposite_event_id,
   initial_event_wick_interaction_at,first_subsequent_wick_intersection_at,
   first_boundary_touch_only_at,first_strict_wick_penetration_at
  ) VALUES (
   v_event_id,v_profile_id,(p->>'session_date')::date,v_method,v_item->>'direction',v_item->>'event_type',
   (v_item->>'started_at')::timestamptz,NULLIF(v_item->>'terminated_at','')::timestamptz,
   NULLIF(v_item->>'termination_reason',''),v_item->>'status',
   COALESCE(v_item->>'outcome_window_status','OPEN'),
   NULLIF(v_item->>'provisional_acceptance_at','')::timestamptz,NULL,NULL,
   NULLIF(v_item->>'initial_event_wick_interaction_at','')::timestamptz,
   NULLIF(v_item->>'first_subsequent_wick_intersection_at','')::timestamptz,
   NULLIF(v_item->>'first_boundary_touch_only_at','')::timestamptz,
   NULLIF(v_item->>'first_strict_wick_penetration_at','')::timestamptz
  );
  v_event_count:=v_event_count+1;
 END LOOP;
 FOR v_item IN SELECT value FROM jsonb_array_elements(p_bundle->'events') LOOP
  v_opposite:=NULLIF(v_item->>'opposite_event_id','')::uuid;
  v_previous:=NULLIF(v_item->>'previous_opposite_event_id','')::uuid;
  IF v_opposite IS NOT NULL THEN
   IF NOT (v_opposite=ANY(v_event_ids)) THEN RAISE EXCEPTION 'Next opposite event link must point inside this session bundle'; END IF;
   UPDATE amt_engine_v17.event_episodes SET opposite_event_id=v_opposite
    WHERE event_id=(v_item->>'event_id')::uuid;
  END IF;
  IF v_previous IS NOT NULL THEN
   IF NOT (v_previous=ANY(v_event_ids)) THEN RAISE EXCEPTION 'Previous opposite event link must point inside this session bundle'; END IF;
   UPDATE amt_engine_v17.event_episodes SET previous_opposite_event_id=v_previous
    WHERE event_id=(v_item->>'event_id')::uuid;
  END IF;
 END LOOP;

 FOR v_item IN SELECT value FROM jsonb_array_elements(p_bundle->'wick_observations') LOOP
  INSERT INTO amt_engine_v17.event_wick_observations(
   event_id,candle_open,wick_intersection,boundary_touch_only,strict_wick_penetration,
   wick_low,wick_high,reference_val,reference_vah,observed_at,observation_type
  ) VALUES (
   (v_item->>'event_id')::uuid,(v_item->>'candle_open')::timestamptz,
   (v_item->>'wick_intersection')::boolean,(v_item->>'boundary_touch_only')::boolean,
   (v_item->>'strict_wick_penetration')::boolean,NULLIF(v_item->>'wick_low','')::numeric,
   NULLIF(v_item->>'wick_high','')::numeric,(v_item->>'reference_val')::numeric,
   (v_item->>'reference_vah')::numeric,(v_item->>'observed_at')::timestamptz,
   v_item->>'observation_type'
  );
  v_wick_count:=v_wick_count+1;
 END LOOP;

 INSERT INTO amt_engine_v17.session_oi_context(
  profile_id,opening_oi,latest_oi,absolute_change,percentage_change,context_state,units_verified
 ) VALUES (
  v_profile_id,NULLIF(v_oi->>'opening_oi','')::numeric,NULLIF(v_oi->>'latest_oi','')::numeric,
  NULLIF(v_oi->>'absolute_change','')::numeric,NULLIF(v_oi->>'percentage_change','')::numeric,
  COALESCE(v_oi->>'context_state','UNAVAILABLE'),COALESCE((v_oi->>'units_verified')::boolean,false)
 );

 INSERT INTO amt_engine_v17.boundary_snapshots(
  profile_id,session_date,scheduled_boundary,cutoff_at,last_valid_completed_candle_open,
  last_valid_completed_candle_close,source_available_at,ingested_at,session_status,active_event_ids,boundary_payload
 ) VALUES (
  v_profile_id,(v_boundary->>'session_date')::date,(v_boundary->>'scheduled_boundary')::timestamptz,
  (v_boundary->>'cutoff_at')::timestamptz,NULLIF(v_boundary->>'last_valid_completed_candle_open','')::timestamptz,
  NULLIF(v_boundary->>'last_valid_completed_candle_close','')::timestamptz,
  NULLIF(v_boundary->>'source_available_at','')::timestamptz,NULLIF(v_boundary->>'ingested_at','')::timestamptz,
  v_boundary->>'session_status',
  ARRAY(SELECT jsonb_array_elements_text(COALESCE(v_boundary->'active_event_ids','[]'::jsonb))::uuid),
  COALESCE(v_boundary->'boundary_payload','{}'::jsonb)
 );

 RETURN v_profile_id;
END;
$function$
;

CREATE OR REPLACE FUNCTION amt_engine_v17.persist_full_session_bundle_unvalidated_internal(p_bundle jsonb, p_test_mode boolean DEFAULT false)
 RETURNS uuid
 LANGUAGE plpgsql
AS $function$
DECLARE p jsonb; b jsonb; v_profile_id uuid; v_item jsonb; v_audit_count int:=0; v_cutoff timestamptz;
BEGIN
 IF p_bundle IS NULL OR jsonb_typeof(p_bundle)<>'object' THEN RAISE EXCEPTION 'Bundle must be an object'; END IF;
 p:=p_bundle->'profile'; b:=p_bundle->'boundary_snapshot';
 IF jsonb_typeof(p)<>'object' OR jsonb_typeof(b)<>'object' THEN RAISE EXCEPTION 'Profile and boundary snapshot are required'; END IF;
 v_cutoff:=NULLIF(p->>'cutoff_at','')::timestamptz;
 IF v_cutoff IS NULL THEN RAISE EXCEPTION 'Writer guard: explicit cutoff required'; END IF;
 IF jsonb_typeof(p_bundle->'developing_snapshots')<>'array' OR jsonb_array_length(p_bundle->'developing_snapshots')<>48 THEN
  RAISE EXCEPTION 'Full session persistence requires exactly 48 developing snapshots';
 END IF;
 IF jsonb_typeof(p_bundle->'atr_observations')<>'array' OR jsonb_array_length(p_bundle->'atr_observations')<>48 THEN
  RAISE EXCEPTION 'Full session persistence requires exactly 48 ATR observations, including NULL/reset rows';
 END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(p_bundle->'developing_snapshots') x
   WHERE NULLIF(x->>'source_available_at','') IS NULL OR NULLIF(x->>'ingested_at','') IS NULL
      OR (x->>'source_available_at')::timestamptz>v_cutoff OR (x->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes') THEN
  RAISE EXCEPTION 'Writer guard: every PRICE snapshot must have source and ingestion receipts at or before cutoff';
 END IF;
 IF (b->>'session_date')::date<>(p->>'session_date')::date
    OR (b->>'scheduled_boundary')::timestamptz<>(p->>'scheduled_boundary')::timestamptz
    OR (b->>'last_valid_completed_candle_close')::timestamptz<>(p->>'scheduled_boundary')::timestamptz
    OR (b->>'last_valid_completed_candle_open')::timestamptz<>(p->>'scheduled_boundary')::timestamptz-interval '30 minutes'
    OR (b->>'cutoff_at')::timestamptz>(b->>'scheduled_boundary')::timestamptz
    OR b->>'session_status'<>'COMPLETE' THEN
  RAISE EXCEPTION 'Boundary snapshot must certify the final expected 30m candle at the fixed boundary';
 END IF;
 IF COALESCE((p->>'cutoff_at')::timestamptz,(b->>'cutoff_at')::timestamptz) IS DISTINCT FROM (b->>'cutoff_at')::timestamptz THEN
  RAISE EXCEPTION 'Profile and boundary cutoff timestamps must match';
 END IF;
 IF NULLIF(b->>'source_available_at','') IS NULL OR NULLIF(b->>'ingested_at','') IS NULL
    OR (b->>'source_available_at')::timestamptz>v_cutoff OR (b->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes' THEN
  RAISE EXCEPTION 'Writer guard: boundary PRICE receipts must be known and at or before cutoff';
 END IF;
 IF jsonb_typeof(p_bundle->'source_audit') IS NOT NULL AND jsonb_typeof(p_bundle->'source_audit')<>'array' THEN
  RAISE EXCEPTION 'source_audit must be an array when supplied';
 END IF;
 IF jsonb_typeof(p_bundle->'source_audit')='array' AND EXISTS(
   SELECT 1 FROM jsonb_array_elements(p_bundle->'source_audit') x
   WHERE NULLIF(x->>'source_available_at','') IS NULL OR NULLIF(x->>'ingested_at','') IS NULL
      OR (x->>'source_available_at')::timestamptz>v_cutoff OR (x->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes') THEN
  RAISE EXCEPTION 'Writer guard: every source-audit receipt must be known and at or before cutoff';
 END IF;
 v_profile_id:=amt_engine_v17.persist_full_session_bundle_internal(p_bundle,p_test_mode);
 FOR v_item IN SELECT value FROM jsonb_array_elements(COALESCE(p_bundle->'source_audit','[]'::jsonb)) LOOP
  INSERT INTO amt_engine_v17.source_candle_audit(source,symbol,series_type,resolution,source_candle_time,canonical_open_time,timestamp_convention,source_available_at,ingested_at,validation_status,validation_detail)
  VALUES(v_item->>'source',v_item->>'symbol',v_item->>'series_type',v_item->>'resolution',(v_item->>'source_candle_time')::timestamptz,
   NULLIF(v_item->>'canonical_open_time','')::timestamptz,v_item->>'timestamp_convention',NULLIF(v_item->>'source_available_at','')::timestamptz,
   NULLIF(v_item->>'ingested_at','')::timestamptz,v_item->>'validation_status',COALESCE(v_item->'validation_detail','{}'::jsonb));
  v_audit_count:=v_audit_count+1;
 END LOOP;
 RETURN v_profile_id;
END; $function$
;

CREATE OR REPLACE FUNCTION amt_engine_v17.persist_validated_dual_series_bundle_fixture(p_bundle jsonb, p_test_mode boolean DEFAULT false)
 RETURNS uuid
 LANGUAGE plpgsql
AS $function$
DECLARE p jsonb; a jsonb; v_source text; v_symbol text; v_date date;
 v_oi_count int; v_oi_available boolean; v_cutoff timestamptz;
BEGIN
 p:=p_bundle->'profile'; a:=p_bundle->'source_audit'; v_cutoff:=NULLIF(p->>'cutoff_at','')::timestamptz;
 IF v_cutoff IS NULL THEN RAISE EXCEPTION 'Persistence blocked: explicit cutoff required'; END IF;
 IF jsonb_typeof(a)<>'array' OR jsonb_array_length(a)<48 OR jsonb_array_length(a)>96 THEN
  RAISE EXCEPTION 'Persistence blocked: 48 PRICE and 0-48 OI audit records required';
 END IF;
 IF jsonb_typeof(p_bundle->'oi_input_audit')<>'array' THEN
  RAISE EXCEPTION 'Persistence blocked: OI receipt evidence missing';
 END IF;
 v_oi_count:=jsonb_array_length(p_bundle->'oi_input_audit');
 v_oi_available:=COALESCE((p_bundle->'oi_context'->>'context_state')<>'UNAVAILABLE',false);
 v_source:=p->>'source'; v_symbol:=p->>'symbol'; v_date:=(p->>'session_date')::date;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(a) x
  WHERE x->>'source' IS DISTINCT FROM v_source OR x->>'resolution'<>'30m' OR x->>'timestamp_convention'<>'OPEN'
   OR NULLIF(x->>'source_candle_time','') IS NULL OR NULLIF(x->>'canonical_open_time','') IS NULL
   OR NULLIF(x->>'source_available_at','') IS NULL OR NULLIF(x->>'ingested_at','') IS NULL
   OR (x->>'source_available_at')::timestamptz>v_cutoff
   OR (x->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes'
   OR (x->>'series_type'='PRICE' AND (x->>'symbol' IS DISTINCT FROM v_symbol OR x->>'validation_status'<>'VALID'))
   OR (x->>'series_type'='OI' AND (x->>'symbol' IS DISTINCT FROM ('OI:'||v_symbol) OR x->>'validation_status' NOT IN ('VALID','QUARANTINED','INVALID')))
   OR x->>'series_type' NOT IN ('PRICE','OI')) THEN
  RAISE EXCEPTION 'Persistence blocked: invalid dual-series source audit identity, metadata or post-grace receipt';
 END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(p_bundle->'oi_input_audit') x
  WHERE NULLIF(x->>'source_available_at','') IS NULL OR NULLIF(x->>'ingested_at','') IS NULL
   OR (x->>'source_available_at')::timestamptz>v_cutoff
   OR (x->>'ingested_at')::timestamptz>v_cutoff+interval '25 minutes') THEN
  RAISE EXCEPTION 'Persistence blocked: OI receipt evidence missing or after permitted grace';
 END IF;
 IF (SELECT count(*) FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE')<>48
 OR (SELECT count(*) FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI')<>v_oi_count
 OR (SELECT count(DISTINCT (x->>'canonical_open_time')::timestamptz) FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE')<>48
 OR (SELECT count(DISTINCT (x->>'canonical_open_time')::timestamptz) FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI')<>v_oi_count THEN
  RAISE EXCEPTION 'Persistence blocked: source audit counts/unique intervals failed';
 END IF;
 IF EXISTS(
  SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI'
   AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(p_bundle->'oi_input_audit') y
    WHERE NULLIF(y->>'source_candle_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(x->>'source_candle_time','')::timestamptz
     AND NULLIF(y->>'canonical_open_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(x->>'canonical_open_time','')::timestamptz
     AND NULLIF(y->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(x->>'source_available_at','')::timestamptz
     AND NULLIF(y->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(x->>'ingested_at','')::timestamptz)
 )
 OR EXISTS(
  SELECT 1 FROM jsonb_array_elements(p_bundle->'oi_input_audit') y
  WHERE NOT EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='OI'
    AND NULLIF(x->>'source_candle_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_candle_time','')::timestamptz
    AND NULLIF(x->>'canonical_open_time','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'canonical_open_time','')::timestamptz
    AND NULLIF(x->>'source_available_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'source_available_at','')::timestamptz
    AND NULLIF(x->>'ingested_at','')::timestamptz IS NOT DISTINCT FROM NULLIF(y->>'ingested_at','')::timestamptz)
 ) THEN
  RAISE EXCEPTION 'Persistence blocked: OI audit differs from supplied OI receipt evidence';
 END IF;
 IF v_oi_available AND (v_oi_count<>48 OR EXISTS(SELECT 1 FROM jsonb_array_elements(a) x
  WHERE x->>'series_type'='OI' AND x->>'validation_status'<>'VALID')
  OR EXISTS(SELECT 1 FROM jsonb_array_elements(a) x WHERE x->>'series_type'='PRICE'
   AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(a) y WHERE y->>'series_type'='OI'
    AND (y->>'canonical_open_time')::timestamptz=(x->>'canonical_open_time')::timestamptz))) THEN
  RAISE EXCEPTION 'Persistence blocked: available OI context requires 48 paired valid OI intervals';
 END IF;
 IF EXISTS(SELECT 1 FROM jsonb_array_elements(a) x
  WHERE (x->>'canonical_open_time')::timestamptz<((v_date::timestamp+time '05:30') AT TIME ZONE 'Asia/Kolkata')
   OR (x->>'canonical_open_time')::timestamptz>=(((v_date::timestamp+time '05:30') AT TIME ZONE 'Asia/Kolkata')+interval '24 hours')
   OR (x->>'canonical_open_time')::timestamptz<>(x->>'source_candle_time')::timestamptz) THEN
  RAISE EXCEPTION 'Persistence blocked: audit timestamps do not match session or OPEN convention';
 END IF;
 RETURN amt_engine_v17.persist_consistent_full_session_bundle(p_bundle,p_test_mode);
END;
$function$
;
