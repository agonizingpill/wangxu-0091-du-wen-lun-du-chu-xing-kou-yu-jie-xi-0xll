-- 船期更新留痕与报班确认；报班与船期更新在同一事务内提交。
ALTER TABLE ferry_inquiries DROP CONSTRAINT ferry_inquiries_state_check;
ALTER TABLE ferry_inquiries ADD CONSTRAINT ferry_inquiries_state_check
    CHECK (state IN ('queued', 'clarify', 'ready', 'no_sailing', 'booked'));

CREATE TABLE ferry_sailing_logs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sailing_code text NOT NULL REFERENCES ferry_sailings(code),
    old_state text,
    new_state text,
    old_passenger_space smallint,
    new_passenger_space smallint,
    old_cycle_space smallint,
    new_cycle_space smallint,
    old_car_space smallint,
    new_car_space smallint,
    changed_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ferry_sailing_logs_code ON ferry_sailing_logs (sailing_code, id);

CREATE TABLE ferry_bookings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    inquiry_id bigint NOT NULL UNIQUE REFERENCES ferry_inquiries(id),
    root_id bigint NOT NULL REFERENCES ferry_inquiries(id),
    sailing_code text NOT NULL REFERENCES ferry_sailings(code),
    arrival_dock text NOT NULL REFERENCES ferry_docks(code),
    choice_reason text NOT NULL,
    booked_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ferry_bookings_root ON ferry_bookings (root_id);
