CREATE TABLE IF NOT EXISTS funnel (
    day TEXT NOT NULL,
    sample TEXT NOT NULL CHECK (sample IN ('traffic','verification')),
    event TEXT NOT NULL,
    scenario TEXT NOT NULL,
    action TEXT NOT NULL,
    n INTEGER NOT NULL CHECK (n > 0),
    PRIMARY KEY (day,sample,event,scenario,action)
) WITHOUT ROWID;
