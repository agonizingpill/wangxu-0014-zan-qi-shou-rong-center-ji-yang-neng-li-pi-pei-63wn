-- Short-term relay care while the original foster household is away.
-- A relay request covers a fixed night range; households volunteer the nights
-- they can take. Planning never creates capacity: every segment must fit a bed
-- that already exists, and a home's beds on any night cannot be overbooked.

CREATE TABLE relay_requests (
    id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    animal text NOT NULL REFERENCES animals(code),
    start_date date NOT NULL,
    end_date date NOT NULL,
    original_home text NOT NULL REFERENCES foster_homes(code),
    status text NOT NULL DEFAULT 'planning'
        CHECK (status IN ('planning','planned','active','completed','gap')),
    created_by text NOT NULL,
    chosen_plan jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (end_date >= start_date)
);

CREATE TABLE relay_nights (
    id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    relay bigint NOT NULL REFERENCES relay_requests(id) ON DELETE CASCADE,
    home text NOT NULL REFERENCES foster_homes(code),
    night_date date NOT NULL,
    UNIQUE (relay, home, night_date)
);
CREATE INDEX relay_nights_lookup ON relay_nights(relay, night_date);

CREATE TABLE relay_segments (
    id bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    relay bigint NOT NULL REFERENCES relay_requests(id) ON DELETE CASCADE,
    home text NOT NULL REFERENCES foster_homes(code),
    start_date date NOT NULL,
    end_date date NOT NULL,
    sequence integer NOT NULL CHECK (sequence > 0),
    status text NOT NULL DEFAULT 'scheduled'
        CHECK (status IN ('scheduled','signing','signed','released')),
    home_confirmation text,
    signed_at timestamptz,
    released_at timestamptz,
    UNIQUE (relay, sequence),
    CHECK (end_date >= start_date)
);

-- Materialize every night covered by a signed segment. These rows drive the
-- per-night capacity check. A home with several beds may host several segments
-- on the same night, so there is deliberately no unique index here: sign-off
-- takes a row lock on foster_homes first, which serializes the capacity check
-- and guarantees that a home's last bed on any night can be claimed by one
-- segment only. Rows live until the segment is released, so retrying a sign-off
-- cannot free the bed a second time.
CREATE TABLE relay_segment_nights (
    segment bigint NOT NULL REFERENCES relay_segments(id) ON DELETE CASCADE,
    home text NOT NULL REFERENCES foster_homes(code),
    night_date date NOT NULL,
    PRIMARY KEY (segment, night_date)
);
CREATE INDEX relay_segment_nights_home_night ON relay_segment_nights(home, night_date);
