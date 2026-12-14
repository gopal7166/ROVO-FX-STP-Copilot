IF OBJECT_ID(N'dbo.canonical_trades', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.canonical_trades (
        trade_id            NVARCHAR(64)   NOT NULL PRIMARY KEY,
        external_agile_id   NVARCHAR(64)   NOT NULL,
        uti                 NVARCHAR(128)  NOT NULL,
        swift_ref_20        NVARCHAR(64)   NULL,
        common_ref_22c      NVARCHAR(64)   NULL,
        currency_pair       NCHAR(7)       NOT NULL,
        buy_ccy             NCHAR(3)       NOT NULL,
        sell_ccy            NCHAR(3)       NOT NULL,
        notional_buy        DECIMAL(18, 2) NOT NULL,
        notional_sell       DECIMAL(18, 2) NOT NULL,
        execution_rate      DECIMAL(18, 6) NOT NULL,
        product_type        NVARCHAR(16)   NOT NULL,
        counterparty_lei    NCHAR(20)      NOT NULL,
        counterparty_name   NVARCHAR(256)  NOT NULL,
        counterparty_bic    NVARCHAR(11)   NOT NULL,
        trade_timestamp_utc DATETIME2(3)   NOT NULL,
        value_date          DATE           NOT NULL,
        stp_status          NVARCHAR(32)   NOT NULL,
        updated_at_utc      DATETIME2(3)   NOT NULL DEFAULT SYSUTCDATETIME()
    );
END
GO

IF OBJECT_ID(N'dbo.trade_id_crosswalk', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.trade_id_crosswalk (
        source_system   NVARCHAR(32)  NOT NULL,
        source_ref      NVARCHAR(128) NOT NULL,
        trade_id        NVARCHAR(64)  NOT NULL,
        resolved_at_utc DATETIME2(3)  NOT NULL DEFAULT SYSUTCDATETIME(),
        CONSTRAINT PK_trade_id_crosswalk PRIMARY KEY (source_system, source_ref),
        CONSTRAINT FK_crosswalk_trade FOREIGN KEY (trade_id) REFERENCES dbo.canonical_trades(trade_id)
    );
END
GO

IF OBJECT_ID(N'dbo.ssi_reference_versioned', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.ssi_reference_versioned (
        ssi_id              NVARCHAR(64) NOT NULL PRIMARY KEY,
        counterparty_lei    NCHAR(20)    NOT NULL,
        currency            NCHAR(3)     NOT NULL,
        correspondent_bic   NVARCHAR(11) NOT NULL,
        beneficiary_account NVARCHAR(64) NOT NULL,
        settlement_method   NVARCHAR(32) NOT NULL,
        version_num         INT          NOT NULL,
        effective_from      DATE         NOT NULL,
        effective_to        DATE         NULL,
        is_active           BIT          NOT NULL DEFAULT 1
    );
END
GO

IF OBJECT_ID(N'dbo.currency_cutoffs_holidays', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.currency_cutoffs_holidays (
        rule_id         NVARCHAR(64)  NOT NULL PRIMARY KEY,
        currency        NCHAR(3)      NOT NULL,
        market_calendar NVARCHAR(32)  NOT NULL,
        cutoff_time_utc TIME(0)       NOT NULL,
        holiday_date    DATE          NULL,
        holiday_name    NVARCHAR(128) NULL,
        effective_from  DATE          NOT NULL,
        effective_to    DATE          NULL
    );
END
GO

IF OBJECT_ID(N'dbo.swift_messages', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.swift_messages (
        msg_id               NVARCHAR(64)   NOT NULL PRIMARY KEY,
        trade_id             NVARCHAR(64)   NOT NULL,
        msg_type             NVARCHAR(16)   NOT NULL,
        direction            NVARCHAR(16)   NOT NULL,
        sender_bic           NVARCHAR(11)   NOT NULL,
        receiver_bic         NVARCHAR(11)   NOT NULL,
        tag_20_ref           NVARCHAR(64)   NULL,
        tag_22c_common_ref   NVARCHAR(64)   NULL,
        tag_57a_account_with NVARCHAR(64)   NULL,
        tag_36_rate          DECIMAL(18, 6) NULL,
        match_status         NVARCHAR(32)   NOT NULL,
        raw_payload          NVARCHAR(MAX)  NOT NULL,
        gcs_uri              NVARCHAR(512)  NULL,
        received_at_utc      DATETIME2(3)   NOT NULL,
        CONSTRAINT FK_swift_trade FOREIGN KEY (trade_id) REFERENCES dbo.canonical_trades(trade_id)
    );
END
GO

IF OBJECT_ID(N'dbo.stp_break_events', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.stp_break_events (
        break_id        NVARCHAR(64)   NOT NULL PRIMARY KEY,
        trade_id        NVARCHAR(64)   NOT NULL,
        source_system   NVARCHAR(32)   NOT NULL,
        error_code      NVARCHAR(32)   NOT NULL,
        break_class     NVARCHAR(64)   NOT NULL,
        severity        NVARCHAR(16)   NOT NULL,
        error_message   NVARCHAR(1000) NOT NULL,
        detected_at_utc DATETIME2(3)   NOT NULL,
        resolved_at_utc DATETIME2(3)   NULL,
        raw_log_gcs_uri NVARCHAR(512)  NULL,
        CONSTRAINT FK_break_trade FOREIGN KEY (trade_id) REFERENCES dbo.canonical_trades(trade_id),
        CONSTRAINT CK_break_class CHECK (
            break_class IN (
                N'SSI mismatch',
                N'cutoff miss',
                N'confirmation mismatch',
                N'insufficient funds',
                N'reference-data error'
            )
        )
    );
END
GO

IF OBJECT_ID(N'dbo.ops_incidents', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.ops_incidents (
        incident_id      NVARCHAR(64)  NOT NULL PRIMARY KEY,
        trade_id         NVARCHAR(64)  NULL,
        break_class      NVARCHAR(64)  NOT NULL,
        currency_pair    NCHAR(7)      NOT NULL,
        counterparty_lei NCHAR(20)     NOT NULL,
        priority         NVARCHAR(8)   NOT NULL,
        status           NVARCHAR(32)  NOT NULL,
        summary          NVARCHAR(500) NOT NULL,
        root_cause_notes NVARCHAR(MAX) NOT NULL,
        resolution_steps NVARCHAR(MAX) NOT NULL,
        created_at_utc   DATETIME2(3)  NOT NULL,
        closed_at_utc    DATETIME2(3)  NULL,
        CONSTRAINT FK_incident_trade FOREIGN KEY (trade_id) REFERENCES dbo.canonical_trades(trade_id)
    );
END
GO

IF OBJECT_ID(N'dbo.copilot_audit_log', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.copilot_audit_log (
        audit_id                NVARCHAR(64)   NOT NULL PRIMARY KEY,
        analyst_id              NVARCHAR(128)  NOT NULL,
        analyst_role            NVARCHAR(32)   NOT NULL,
        trade_id                NVARCHAR(64)   NULL,
        raw_query_redacted      NVARCHAR(MAX)  NOT NULL,
        predicted_break_class   NVARCHAR(64)   NULL,
        retrieved_evidence_json NVARCHAR(MAX)  NOT NULL,
        model_version           NVARCHAR(64)   NOT NULL,
        prompt_version          NVARCHAR(64)   NOT NULL,
        response_json           NVARCHAR(MAX)  NOT NULL,
        confidence_score        DECIMAL(5, 4)  NULL,
        analyst_confirmed       BIT            NULL,
        analyst_feedback        NVARCHAR(1000) NULL,
        created_at_utc          DATETIME2(3)   NOT NULL DEFAULT SYSUTCDATETIME()
    );
END
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_trades_pair_lei' AND object_id = OBJECT_ID(N'dbo.canonical_trades'))
    CREATE INDEX IX_trades_pair_lei ON dbo.canonical_trades (currency_pair, counterparty_lei, value_date);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_ssi_lookup' AND object_id = OBJECT_ID(N'dbo.ssi_reference_versioned'))
    CREATE INDEX IX_ssi_lookup ON dbo.ssi_reference_versioned (counterparty_lei, currency, effective_from, effective_to);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_breaks_trade_class' AND object_id = OBJECT_ID(N'dbo.stp_break_events'))
    CREATE INDEX IX_breaks_trade_class ON dbo.stp_break_events (trade_id, break_class, detected_at_utc DESC);
GO

IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name = N'IX_incidents_similarity' AND object_id = OBJECT_ID(N'dbo.ops_incidents'))
    CREATE INDEX IX_incidents_similarity ON dbo.ops_incidents (break_class, currency_pair, counterparty_lei);
GO