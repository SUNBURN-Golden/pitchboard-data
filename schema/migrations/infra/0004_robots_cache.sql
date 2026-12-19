-- Legacy host_state robots entries have no scheme or validation provenance.
-- Leave them unused. Throttles, halts and failure counts remain per host.
CREATE TABLE robots_cache(
  origin TEXT PRIMARY KEY,
  status INTEGER NOT NULL,
  fetched_at REAL NOT NULL,
  rules TEXT  -- validated 200 text only, NULL on an invalid response or other status
);
