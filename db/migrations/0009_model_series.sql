-- Extra rows read from your models (e.g. SK hynix DRAM price assumptions), for panels such as DRAM price watch.
-- New table only.
CREATE TABLE IF NOT EXISTS model_series (
    company     TEXT NOT NULL,          -- key in config/models.yaml
    series      TEXT NOT NULL,          -- key given in the config (e.g. dram_asp_yoy)
    label       TEXT NOT NULL,          -- column label as in the model: 2028E, Q3'26E, FY2027E ...
    ord         INTEGER NOT NULL,       -- column order
    value       REAL NOT NULL,
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (company, series, label)
);
