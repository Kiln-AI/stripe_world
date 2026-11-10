-- Payment Links (stripe-bench decision D-025, QUIRKS Q-04a): the five operations the real
-- Stripe MCP catalogues (create, retrieve, list, update, line items). No fixture writes a
-- link, so both tables ship empty and every existing row and id stays where it was.
--
-- `payment_links.created` is world-internal: the payment_link object has no `created`
-- field, but every listable row carries its creation instant (data_model §3.1).

CREATE TABLE payment_links (
    id                         TEXT PRIMARY KEY,
    x_seq                      INTEGER NOT NULL,
    created                    TEXT NOT NULL,
    active                     INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    after_completion           TEXT NOT NULL CHECK (json_valid(after_completion) AND json_type(after_completion) = 'object'),
    allow_promotion_codes      INTEGER NOT NULL DEFAULT 0 CHECK (allow_promotion_codes IN (0, 1)),
    billing_address_collection TEXT NOT NULL DEFAULT 'auto' CHECK (billing_address_collection IN ('auto', 'required')),
    currency                   TEXT NOT NULL,
    custom_text                TEXT NOT NULL CHECK (json_valid(custom_text) AND json_type(custom_text) = 'object'),
    customer_creation          TEXT NOT NULL DEFAULT 'if_required' CHECK (customer_creation IN ('always', 'if_required')),
    inactive_message           TEXT,
    invoice_creation           TEXT CHECK (invoice_creation IS NULL OR (json_valid(invoice_creation) AND json_type(invoice_creation) = 'object')),
    metadata                   TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(metadata) AND json_type(metadata) = 'object'),
    payment_method_collection  TEXT NOT NULL DEFAULT 'always' CHECK (payment_method_collection IN ('always', 'if_required')),
    phone_number_collection    TEXT NOT NULL CHECK (json_valid(phone_number_collection) AND json_type(phone_number_collection) = 'object'),
    restrictions               TEXT CHECK (restrictions IS NULL OR (json_valid(restrictions) AND json_type(restrictions) = 'object')),
    submit_type                TEXT NOT NULL DEFAULT 'auto' CHECK (submit_type IN ('auto', 'book', 'donate', 'pay', 'subscribe')),
    subscription_data          TEXT CHECK (subscription_data IS NULL OR (json_valid(subscription_data) AND json_type(subscription_data) = 'object')),
    tax_id_collection          TEXT NOT NULL CHECK (json_valid(tax_id_collection) AND json_type(tax_id_collection) = 'object'),
    url                        TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX payment_links_by_seq    ON payment_links (x_seq DESC);
CREATE INDEX        payment_links_by_active ON payment_links (active, x_seq DESC);

-- A link's line items (`item` objects), in the order the create named them: the list and
-- the `expand[]=line_items` envelope both read oldest-first. Quantity and the
-- adjustable-quantity settings are the only fields an update may change.
CREATE TABLE payment_link_line_items (
    id                  TEXT PRIMARY KEY,
    x_seq               INTEGER NOT NULL,
    created             TEXT NOT NULL,
    payment_link        TEXT NOT NULL REFERENCES payment_links (id),
    price               TEXT NOT NULL REFERENCES prices (id),
    quantity            INTEGER NOT NULL CHECK (quantity >= 0),
    adjustable_quantity TEXT CHECK (adjustable_quantity IS NULL OR (json_valid(adjustable_quantity) AND json_type(adjustable_quantity) = 'object'))
) STRICT;

CREATE UNIQUE INDEX payment_link_line_items_by_seq  ON payment_link_line_items (x_seq DESC);
CREATE INDEX        payment_link_line_items_by_link ON payment_link_line_items (payment_link, x_seq);

INSERT INTO counters (name, value) VALUES ('payment_links', 0), ('payment_link_line_items', 0);
