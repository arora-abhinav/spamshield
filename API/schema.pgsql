--Table for all predictions containng message, prediction and timestamp
CREATE TABLE IF NOT EXISTS prediction(
    id SERIAL PRIMARY KEY,
    --Ham or spam are the only 2 predictions, char count is 4
    classification VARCHAR(4),
    confidence FLOAT,
    "timestamp" TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    device_id TEXT
);

--Table for containing feedback -> will be useful for retraining model
CREATE TABLE IF NOT EXISTS feedback(
    id SERIAL PRIMARY KEY,
    prediction_id INT,
    message TEXT DEFAULT NULL,
    actual varchar(4),
    --Creating the foreign key
    CONSTRAINT fk_prediction FOREIGN KEY(prediction_id) REFERENCES prediction(id),
    "timestamp" TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

--Table for checking if user consent allows us to store messages for spam retraining and prediction
CREATE TABLE IF NOT EXISTS consent(
    id SERIAL PRIMARY KEY,
    device_id TEXT NOT NULL UNIQUE,
    opt_in BOOLEAN DEFAULT FALSE,
    --Start of the current opt-in period: only feedback given after this may have its message stored
    opted_in_at TIMESTAMP,
    --Last /delete_stored_spam call: queued messages from before this are dropped by the worker
    data_deleted_at TIMESTAMP
);

--Table for storing refresh tokens (refresh_token holds a SHA-256 hex hash, never the raw token)
CREATE TABLE IF NOT EXISTS device_refresh_token(
    id SERIAL PRIMARY KEY,
    device_id TEXT NOT NULL,
    refresh_token TEXT NOT NULL,
    "timestamp" TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

--Indexes for the per-device queries in main.py
CREATE INDEX IF NOT EXISTS idx_prediction_device_timestamp ON prediction(device_id, "timestamp");
CREATE INDEX IF NOT EXISTS idx_feedback_prediction_id ON feedback(prediction_id);
CREATE INDEX IF NOT EXISTS idx_device_refresh_token_device_id ON device_refresh_token(device_id);
