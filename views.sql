-- Business rules as views. sql_tool.connect() loads this file into every session.
-- Use these views for claim figures; the raw tables stay available for anything else.
-- getvariable('as_of') is the reference date ("today"). Only run_sql.py leaves it unset.

-- Codes are stored inconsistently ('001' in lookup, 1 in provider.type): compare via norm_code.
CREATE MACRO norm_code(x) AS ltrim(trim(CAST(x AS VARCHAR)), '0');

-- lookup repeats some rows (every PROVIDER_REGION twice). One row per (type, code) here.
CREATE VIEW lookup_clean AS
SELECT type, norm_code(value) AS code, min(trim(descr)) AS descr
FROM lookup
GROUP BY type, norm_code(value);

-- One row per provider record, with type and region names.
-- provider_key / provider_name merge records that are one provider entered twice: names equal
-- after dropping case, spaces and punctuation, same country ('Cedar Clinic 5' = 'cedar clinic 5.').
-- Group per-provider figures by provider_key.
CREATE VIEW provider_clean AS
SELECT p.provider_id,
       min(p.provider_id) OVER same AS provider_key,
       arg_min(p.name, p.provider_id) OVER same AS provider_name,
       coalesce(t.descr, 'Unknown') AS provider_type,
       coalesce(p.country_code, 'Unknown') AS country_code,
       coalesce(r.descr, 'Unknown') AS region
FROM (SELECT * FROM provider QUALIFY row_number() OVER (PARTITION BY provider_id ORDER BY name) = 1) p
LEFT JOIN lookup_clean t ON t.type = 'PROVIDER_TYPE' AND t.code = norm_code(p.type)
LEFT JOIN lookup_clean r ON r.type = 'PROVIDER_REGION' AND r.code = norm_code(p.region)
WINDOW same AS (PARTITION BY regexp_replace(lower(p.name), '[^a-z0-9]', '', 'g'), p.country_code);

-- One row per doctor, with the specialty name.
CREATE VIEW doctor_clean AS
SELECT d.doctor_id, d.name AS doctor_name, coalesce(s.descr, 'Unknown') AS specialty
FROM (SELECT * FROM doctor QUALIFY row_number() OVER (PARTITION BY doctor_id ORDER BY name) = 1) d
LEFT JOIN lookup_clean s ON s.type = 'SPECIALTY' AND s.code = norm_code(d.specialty);

-- One row per claim, as known at the end of the as-of day.
--  * Edited claims are loaded again: only the latest version (by loaded_at) counts, and
--    versions loaded after the as-of date are ignored.
--  * Visits dated after the as-of date are left out (bad or future data).
--  * is_approved: approved_on set and voided_on not set (rejected_on does not change that).
--  * *_sgd = local amount / currency_rate (currency_rate = local units per 1 SGD).
--  * Claims without a known provider or doctor are labelled 'Unknown', never dropped.
CREATE VIEW claim_clean AS
WITH latest AS (
    SELECT *
    FROM claim
    WHERE loaded_at < coalesce(getvariable('as_of'), DATE '9999-12-30') + 1
    QUALIFY row_number() OVER (PARTITION BY claim_id ORDER BY loaded_at DESC) = 1
)
SELECT c.claim_id,
       c.visit_date,
       strftime(c.visit_date, '%Y-%m') AS visit_month,
       c.approved_on IS NOT NULL AND c.voided_on IS NULL AS is_approved,
       c.approved_on, c.rejected_on, c.voided_on,
       c.currency_code, c.currency_rate,
       c.claim_amt,                                      -- net, local currency: "claim amount"
       c.claim_amt / c.currency_rate AS claim_amt_sgd,
       c.grand_total,                                    -- gross incl. tax, local currency
       c.grand_total / c.currency_rate AS grand_total_sgd,
       c.provider_id,
       p.provider_key,
       coalesce(p.provider_name, 'Unknown') AS provider_name,
       coalesce(p.provider_type, 'Unknown') AS provider_type,
       coalesce(p.country_code, 'Unknown') AS country_code,
       coalesce(p.region, 'Unknown') AS region,
       d.doctor_id,
       coalesce(d.doctor_name, 'Unknown') AS doctor_name,
       coalesce(d.specialty, 'Unknown') AS specialty,
       coalesce(v.descr, 'Unknown') AS visit_type,
       c.loaded_at
FROM latest c
LEFT JOIN provider_clean p ON p.provider_id = c.provider_id
LEFT JOIN doctor_clean d ON d.doctor_id = try_cast(trim(c.doctor_id) AS BIGINT)
LEFT JOIN lookup_clean v ON v.type = 'VISIT_TYPE' AND v.code = norm_code(c.visit_type)
WHERE c.visit_date <= coalesce(getvariable('as_of'), DATE '9999-12-30');

-- One row per (claim, diagnosis code). The raw table repeats some pairs, and codes missing from
-- ref_icd show as 'Unknown'. A claim can have several diagnoses: count DISTINCT claim_id, and never
-- sum claim amounts after joining this view (each claim would count once per diagnosis).
CREATE VIEW diagnosis_clean AS
SELECT DISTINCT cd.claim_id, cd.icd_id,
       coalesce(r.icd_code, 'Unknown') AS icd_code,
       coalesce(r.descr, 'Unknown') AS diagnosis
FROM claim_diagnosis cd
LEFT JOIN (SELECT icd_id, min(icd_code) AS icd_code, min(descr) AS descr FROM ref_icd GROUP BY icd_id) r
       ON r.icd_id = cd.icd_id;

-- One row per drug line of a claim in claim_clean, with that claim's approval flag and visit date,
-- and the line cost in SGD at the claim's rate.
CREATE VIEW drug_line_clean AS
SELECT cd.claim_id, c.visit_date, c.visit_month, c.is_approved,
       cd.drug_id,
       coalesce(dr.name, 'Unknown') AS drug_name,
       coalesce(t.descr, 'Unknown') AS drug_type,
       cd.qty, cd.cost, cd.cost / c.currency_rate AS cost_sgd
FROM claim_drug cd
JOIN claim_clean c ON c.claim_id = cd.claim_id
LEFT JOIN (SELECT drug_id, min(name) AS name, min(type) AS type FROM drug GROUP BY drug_id) dr
       ON dr.drug_id = cd.drug_id
LEFT JOIN lookup_clean t ON t.type = 'DRUG_TYPE' AND t.code = norm_code(dr.type);
