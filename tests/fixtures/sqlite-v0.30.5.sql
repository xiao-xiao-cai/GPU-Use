-- Table definitions from a fresh database initialized by v0.30.5.

CREATE TABLE administrators (
    id INTEGER PRIMARY KEY CHECK (id=1), username TEXT NOT NULL, password_hash TEXT NOT NULL
);

CREATE TABLE automation_rules (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, instance_id TEXT NOT NULL,
    region TEXT NOT NULL, zone TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL,
    config TEXT NOT NULL, channels TEXT NOT NULL, status TEXT NOT NULL,
    version INTEGER NOT NULL, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    armed_at INTEGER NOT NULL, evidence_after INTEGER NOT NULL, skip_due_before INTEGER NOT NULL,
    progress TEXT NOT NULL, evidence TEXT NOT NULL
);

CREATE TABLE availability_catalog_items (
    key TEXT PRIMARY KEY, region TEXT NOT NULL, zone TEXT NOT NULL,
    gpu_model TEXT NOT NULL, instance_type TEXT NOT NULL, listed_at INTEGER NOT NULL
);

CREATE TABLE availability_catalog_rounds (
    slot INTEGER PRIMARY KEY, observed_at INTEGER NOT NULL
);

CREATE TABLE availability_catalog_samples (
    key TEXT NOT NULL REFERENCES availability_catalog_items(key) ON DELETE CASCADE,
    slot INTEGER NOT NULL REFERENCES availability_catalog_rounds(slot) ON DELETE CASCADE,
    available INTEGER CHECK(available IN (0,1)), PRIMARY KEY(key,slot)
);

CREATE TABLE availability_hourly_counts (
    source TEXT NOT NULL, key TEXT NOT NULL, hour INTEGER NOT NULL, value INTEGER NOT NULL,
    count INTEGER NOT NULL CHECK(count>0), PRIMARY KEY(source,key,hour,value)
);

CREATE TABLE availability_migrations (name TEXT PRIMARY KEY);

CREATE TABLE availability_pool_items (
    id INTEGER PRIMARY KEY, region TEXT NOT NULL, zone TEXT NOT NULL,
    gpu_model TEXT NOT NULL, pool TEXT NOT NULL CHECK(pool IN ('exclusive','spot')),
    listed_at INTEGER NOT NULL, remaining_cards INTEGER CHECK(remaining_cards >= 0),
    provider_updated_at INTEGER, observed_at INTEGER NOT NULL,
    unsupported INTEGER NOT NULL CHECK(unsupported IN (0,1)),
    catalog_listed INTEGER NOT NULL DEFAULT 1 CHECK(catalog_listed IN (0,1)),
    UNIQUE(region,zone,gpu_model,pool)
);

CREATE TABLE availability_pool_peaks (
    region TEXT NOT NULL, zone TEXT NOT NULL, gpu_model TEXT NOT NULL,
    pool TEXT NOT NULL CHECK(pool IN ('exclusive','spot')),
    cards INTEGER NOT NULL CHECK(cards > 0), provider_updated_at INTEGER NOT NULL,
    PRIMARY KEY(region,zone,gpu_model,pool)
);

CREATE TABLE availability_pool_samples (
    item_id INTEGER NOT NULL REFERENCES availability_pool_items(id) ON DELETE CASCADE,
    slot INTEGER NOT NULL, provider_updated_at INTEGER NOT NULL,
    remaining_cards INTEGER NOT NULL CHECK(remaining_cards >= 0),
    PRIMARY KEY(item_id,slot)
);

CREATE TABLE availability_reminders (
    watch_id TEXT PRIMARY KEY REFERENCES watches(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK(mode IN ('advance','when_available')), channels TEXT NOT NULL
);

CREATE TABLE availability_watch_samples (
    watch_id TEXT NOT NULL REFERENCES watches(id) ON DELETE CASCADE, slot INTEGER NOT NULL,
    observed_at INTEGER NOT NULL, available INTEGER CHECK(available IN (0,1)),
    PRIMARY KEY(watch_id,slot)
);

CREATE TABLE billing_orders (
    billing_project_id TEXT NOT NULL, order_no TEXT NOT NULL, project_id TEXT NOT NULL, cycle TEXT NOT NULL,
    order_type TEXT NOT NULL, resource_id TEXT, resource_type TEXT NOT NULL, name TEXT, charge_type TEXT,
    created_at INTEGER, start_at INTEGER, end_at INTEGER, category TEXT NOT NULL, instance_id TEXT,
    cash_cents INTEGER, order_cents INTEGER, coupon_cents INTEGER, credit_cents INTEGER,
    PRIMARY KEY(billing_project_id,order_no)
);

CREATE TABLE billing_projects (
    project_id TEXT PRIMARY KEY, billing_project_id TEXT NOT NULL UNIQUE, names TEXT NOT NULL
);

CREATE TABLE billing_sync (
    project_id TEXT NOT NULL, cycle TEXT NOT NULL, attempted_at INTEGER NOT NULL,
    synced_at INTEGER, error TEXT, PRIMARY KEY(project_id,cycle)
);

CREATE TABLE capacity_profiles (
    project_id TEXT NOT NULL, scope TEXT NOT NULL, members TEXT NOT NULL,
    revision TEXT NOT NULL, checked_at INTEGER, next_at INTEGER NOT NULL,
    results TEXT NOT NULL DEFAULT '{}', error TEXT,
    PRIMARY KEY(project_id,scope)
);

CREATE TABLE capacity_samples (
    key TEXT NOT NULL, slot INTEGER NOT NULL, observed_at INTEGER NOT NULL,
    available INTEGER CHECK(available IN (0,1)), PRIMARY KEY(key,slot)
);

CREATE TABLE cardless_profiles (
    region TEXT NOT NULL, zone TEXT NOT NULL, spec TEXT NOT NULL,
    cpu INTEGER NOT NULL, memory_gb INTEGER NOT NULL, standard_hourly_cny TEXT,
    PRIMARY KEY(region,zone,spec)
);

CREATE TABLE catalog_watch_bindings (
    watch_id TEXT PRIMARY KEY REFERENCES watches(id) ON DELETE CASCADE,
    project_id TEXT NOT NULL, catalog_spec_id TEXT NOT NULL,
    baseline_at INTEGER, baseline_available INTEGER CHECK(baseline_available IN (0,1)),
    UNIQUE(project_id,catalog_spec_id)
);

CREATE TABLE dashboard_billed_cost_daily (
    project_id TEXT NOT NULL, day INTEGER NOT NULL, instance_id TEXT NOT NULL, totals TEXT NOT NULL,
    PRIMARY KEY(project_id,day,instance_id),
    FOREIGN KEY(project_id,day) REFERENCES dashboard_billed_cost_days(project_id,day) ON DELETE CASCADE
);

CREATE TABLE dashboard_billed_cost_days (
    project_id TEXT NOT NULL, day INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    computed_revision INTEGER, computed_at INTEGER, PRIMARY KEY(project_id,day)
);

CREATE TABLE dashboard_cardless_intervals (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
    rate TEXT, rate_source TEXT, PRIMARY KEY(project_id,instance_id,start)
);

CREATE TABLE dashboard_cost_daily (
    project_id TEXT NOT NULL, day INTEGER NOT NULL, instance_id TEXT NOT NULL,
    data_through INTEGER NOT NULL, name TEXT NOT NULL, gpu_model TEXT, charge_type TEXT,
    totals TEXT NOT NULL, PRIMARY KEY(project_id,day,instance_id)
);

CREATE TABLE dashboard_cost_dirty_days (
    project_id TEXT NOT NULL, day INTEGER NOT NULL, instance_id TEXT NOT NULL,
    due_at INTEGER NOT NULL, revision INTEGER NOT NULL, backfill INTEGER NOT NULL,
    PRIMARY KEY(project_id,day,instance_id)
);

CREATE TABLE dashboard_cost_history_imports (project_id TEXT PRIMARY KEY);

CREATE TABLE dashboard_cost_intervals (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, start INTEGER NOT NULL,
    end INTEGER NOT NULL, boot INTEGER NOT NULL, name TEXT NOT NULL, gpu_model TEXT,
    gpu INTEGER NOT NULL, charge_type TEXT, platform_rate TEXT, load REAL,
    low_cards TEXT, busy_cards INTEGER NOT NULL, active INTEGER NOT NULL, cpu_load INTEGER, memory_load INTEGER,
    PRIMARY KEY(project_id,instance_id,start)
);

CREATE TABLE dashboard_cost_manual_rates (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, effective_at INTEGER NOT NULL,
    hourly_rate TEXT NOT NULL, PRIMARY KEY(project_id,instance_id,effective_at)
);

CREATE TABLE dashboard_cost_progress (
    project_id TEXT PRIMARY KEY, first_at INTEGER, sampled_at INTEGER NOT NULL,
    gap_limit INTEGER NOT NULL, instances TEXT
);

CREATE TABLE dashboard_cost_rollup_state (name TEXT PRIMARY KEY);

CREATE TABLE dashboard_usage_days (
    project_id TEXT NOT NULL, day INTEGER NOT NULL, observed_seconds INTEGER NOT NULL,
    PRIMARY KEY(project_id,day)
);

CREATE TABLE dashboard_usage_instance_days (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, day INTEGER NOT NULL,
    name TEXT NOT NULL, gpu_model TEXT, gpu_seconds INTEGER NOT NULL,
    utilization_gpu_seconds REAL NOT NULL, PRIMARY KEY(project_id,day,instance_id)
);

CREATE TABLE dashboard_usage_progress (
    project_id TEXT PRIMARY KEY, first_at INTEGER, sampled_at INTEGER NOT NULL,
    gap_limit INTEGER NOT NULL, instances TEXT
);

CREATE TABLE external_shutdown_observations (
    run_id TEXT PRIMARY KEY REFERENCES task_runs(id) ON DELETE CASCADE,
    instance_id TEXT NOT NULL, region TEXT NOT NULL, zone TEXT NOT NULL, stop_at INTEGER NOT NULL
);

CREATE TABLE gpu_notice_episodes (
    event_id TEXT PRIMARY KEY, outcome TEXT NOT NULL, observed_at INTEGER NOT NULL
);

CREATE TABLE gpu_notice_states (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, started_at INTEGER NOT NULL,
    memory TEXT, monitoring TEXT, PRIMARY KEY(project_id,instance_id)
);

CREATE TABLE idle_episodes (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, started_at INTEGER NOT NULL,
    episode_at INTEGER, threshold REAL NOT NULL, warmup_minutes INTEGER NOT NULL,
    PRIMARY KEY(project_id,instance_id), FOREIGN KEY(project_id,instance_id)
        REFERENCES idle_state(project_id,instance_id) ON DELETE CASCADE
);

CREATE TABLE idle_notice_resolutions (
    notification_id INTEGER PRIMARY KEY REFERENCES notifications(id) ON DELETE CASCADE,
    outcome TEXT NOT NULL, observed_at INTEGER NOT NULL
);

CREATE TABLE idle_notification_runs (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, start_time INTEGER NOT NULL,
    run_id TEXT NOT NULL REFERENCES task_runs(id), PRIMARY KEY(project_id,instance_id)
);

CREATE TABLE idle_snoozes (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, until INTEGER,
    PRIMARY KEY(project_id,instance_id)
);

CREATE TABLE idle_state (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, started_at INTEGER NOT NULL,
    last_sample_at INTEGER NOT NULL, first_idle_at INTEGER, labels TEXT,
    notified INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(project_id,instance_id)
);

CREATE TABLE image_catalog_migrations (name TEXT PRIMARY KEY);

CREATE TABLE image_sources (
    scope TEXT NOT NULL, kind TEXT NOT NULL, next_at INTEGER NOT NULL,
    batch_id TEXT, PRIMARY KEY(scope,kind)
);

CREATE TABLE instance_capacity_checks (
    scope TEXT PRIMARY KEY, checked_at INTEGER NOT NULL, available INTEGER
);

CREATE TABLE instance_gpu_boot_specs (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, region TEXT NOT NULL,
    zone TEXT NOT NULL, gpu_model TEXT NOT NULL, create_time INTEGER,
    gpu INTEGER NOT NULL CHECK(gpu>0), cpu INTEGER NOT NULL CHECK(cpu>0),
    memory_gb INTEGER NOT NULL CHECK(memory_gb>0), cpu_platform TEXT,
    PRIMARY KEY(project_id,instance_id)
);

CREATE TABLE instance_history (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, snapshot TEXT NOT NULL,
    state TEXT NOT NULL, observed_at INTEGER NOT NULL, run_id TEXT,
    PRIMARY KEY(project_id,instance_id)
);

CREATE TABLE instance_jupyter_overrides (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, url TEXT NOT NULL,
    PRIMARY KEY(project_id, instance_id)
);

CREATE TABLE instance_purchase_previews (
    id TEXT PRIMARY KEY, snapshot TEXT NOT NULL, expires_at INTEGER NOT NULL
);

CREATE TABLE instance_quotes (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, config TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','ready','failed','expired')),
    created_at INTEGER NOT NULL, quoted_at INTEGER, expires_at INTEGER,
    price TEXT, reason TEXT, run_id TEXT UNIQUE REFERENCES task_runs(id)
);

CREATE TABLE instance_resize_quotes (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, instance_id TEXT NOT NULL, spec_id TEXT NOT NULL,
    expected TEXT NOT NULL, target TEXT NOT NULL, created_at INTEGER NOT NULL,
    state TEXT NOT NULL, amount TEXT, available INTEGER, checked_at INTEGER, error TEXT, run_id TEXT
);

CREATE TABLE inventory_price_targets (
    project_id TEXT NOT NULL, spec_id TEXT NOT NULL, PRIMARY KEY(project_id,spec_id)
);

CREATE TABLE inventory_prices (
    project_id TEXT NOT NULL, spec_id TEXT NOT NULL, charge_type TEXT NOT NULL,
    accessed_at INTEGER NOT NULL, next_at INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','ready','failed')),
    amount TEXT, source TEXT, observed_at INTEGER, error TEXT,
    PRIMARY KEY(project_id,spec_id,charge_type)
);

CREATE TABLE login_attempts (
    client TEXT PRIMARY KEY, window_started INTEGER NOT NULL, attempts INTEGER NOT NULL
);

CREATE TABLE mcp_credentials (
    id INTEGER PRIMARY KEY,
    credential_id TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    key_id TEXT UNIQUE,
    name TEXT NOT NULL DEFAULT '旧版 MCP Key',
    manage INTEGER NOT NULL DEFAULT 1,
    ssh INTEGER NOT NULL DEFAULT 1,
    expires_at INTEGER,
    last_used_at INTEGER,
    revoked_at INTEGER
);

CREATE TABLE mcp_previews (
    id TEXT PRIMARY KEY, credential_id TEXT NOT NULL, operation TEXT NOT NULL,
    data TEXT NOT NULL, expires_at INTEGER NOT NULL
);

CREATE TABLE mcp_receipts (
    credential_id TEXT NOT NULL, request_id TEXT NOT NULL, operation TEXT NOT NULL,
    payload_hash TEXT NOT NULL, project_id TEXT, result TEXT NOT NULL, created_at INTEGER NOT NULL,
    PRIMARY KEY(credential_id,request_id)
);

CREATE TABLE metrics (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, metric TEXT NOT NULL,
    label TEXT NOT NULL, sampled_at INTEGER NOT NULL, value REAL NOT NULL,
    PRIMARY KEY(project_id, instance_id, metric, label, sampled_at)
);

CREATE TABLE notice_cadence (
    episode_id TEXT NOT NULL, channel TEXT NOT NULL, event_id TEXT NOT NULL,
    enqueued_at INTEGER NOT NULL, PRIMARY KEY(episode_id,channel)
);

CREATE TABLE notifications (
    id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, channel TEXT NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT, created_at INTEGER NOT NULL,
    next_at INTEGER NOT NULL, delivered_at INTEGER, read_at INTEGER, UNIQUE(event_id, channel)
);

CREATE TABLE recovery_log (
    id INTEGER PRIMARY KEY, backup_at INTEGER NOT NULL, restored_at INTEGER NOT NULL,
    reviewed_at INTEGER, note TEXT
);

CREATE TABLE recovery_purchases (
    task_id TEXT PRIMARY KEY, adjustment INTEGER NOT NULL CHECK(adjustment>=0)
);

CREATE TABLE refresh_batches (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, project_id TEXT,
    requested_at INTEGER NOT NULL
);

CREATE TABLE refresh_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES refresh_batches(id) ON DELETE CASCADE,
    kind TEXT NOT NULL, scope TEXT NOT NULL, finished_at INTEGER, error TEXT,
    UNIQUE(batch_id, scope)
);

CREATE TABLE refresh_requests (
    kind TEXT NOT NULL, scope TEXT NOT NULL, requested_at INTEGER NOT NULL, PRIMARY KEY(kind, scope)
);

CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY, csrf_token TEXT NOT NULL, expires_at INTEGER NOT NULL
);

CREATE TABLE settings (
    name TEXT PRIMARY KEY, value TEXT NOT NULL
);

CREATE TABLE shutdown_owners (
    project_id TEXT NOT NULL, instance_id TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES task_runs(id),
    task_id TEXT REFERENCES tasks(id), region TEXT NOT NULL, zone TEXT NOT NULL, stop_at INTEGER NOT NULL,
    PRIMARY KEY(project_id, instance_id)
);

CREATE TABLE snapshots (
    kind TEXT NOT NULL, scope TEXT NOT NULL, data TEXT NOT NULL DEFAULT '[]',
    success_at INTEGER, error TEXT, PRIMARY KEY(kind, scope)
);

CREATE TABLE stock_history (
    watch_id TEXT NOT NULL, sampled_at INTEGER NOT NULL, available INTEGER,
    error TEXT, PRIMARY KEY(watch_id, sampled_at)
);

CREATE TABLE stock_notice_baselines (
    watch_id TEXT PRIMARY KEY REFERENCES watches(id) ON DELETE CASCADE, available INTEGER NOT NULL
);

CREATE TABLE storage_cost_daily (
    project_id TEXT NOT NULL, region TEXT NOT NULL, zone TEXT NOT NULL, kind TEXT NOT NULL,
    day INTEGER NOT NULL, resource_id TEXT NOT NULL, instance_id TEXT NOT NULL, source TEXT NOT NULL,
    name TEXT, charge_type TEXT, cost TEXT NOT NULL,
    start INTEGER NOT NULL, end INTEGER NOT NULL,
    covered_seconds INTEGER NOT NULL, priced_seconds INTEGER NOT NULL, missing_seconds INTEGER NOT NULL,
    PRIMARY KEY(project_id,region,zone,kind,day,resource_id,instance_id,source)
);

CREATE TABLE storage_cost_samples (
    project_id TEXT NOT NULL, region TEXT NOT NULL, zone TEXT NOT NULL, kind TEXT NOT NULL,
    sampled_at INTEGER NOT NULL, started_at INTEGER NOT NULL, resources TEXT,
    PRIMARY KEY(project_id,region,zone,kind,sampled_at)
);

CREATE TABLE storage_prices (
    scope TEXT NOT NULL, source TEXT NOT NULL, amount TEXT, checked_at INTEGER NOT NULL,
    observed_at INTEGER, PRIMARY KEY(scope,source)
);

CREATE TABLE system_status (
    component TEXT PRIMARY KEY, success_at INTEGER, error TEXT
);

CREATE TABLE task_audit (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES task_runs(id),
    action TEXT NOT NULL, data TEXT NOT NULL, created_at INTEGER NOT NULL
);

CREATE TABLE task_operations (
    id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES task_runs(id),
    project_id TEXT NOT NULL, action TEXT NOT NULL, state TEXT NOT NULL, fingerprint TEXT,
    data TEXT NOT NULL, request_id TEXT, cloud_code TEXT, created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE task_previews (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    task_version INTEGER NOT NULL, definition_hash TEXT NOT NULL, token TEXT NOT NULL
);

CREATE TABLE task_run_warning_dismissals (
    run_id TEXT NOT NULL PRIMARY KEY REFERENCES task_runs(id) ON DELETE CASCADE
);

CREATE TABLE task_runs (
    id TEXT PRIMARY KEY, task_id TEXT REFERENCES tasks(id), project_id TEXT NOT NULL,
    scheduled_at INTEGER NOT NULL, deadline_at INTEGER NOT NULL, request_id TEXT UNIQUE,
    state TEXT NOT NULL, phase TEXT, reason TEXT, snapshot TEXT NOT NULL,
    result TEXT NOT NULL DEFAULT '{}', next_check INTEGER NOT NULL,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, stopped INTEGER NOT NULL DEFAULT 0,
    source_task_id TEXT, cancel_shutdown_on_confirmation INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE tasks (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, status TEXT NOT NULL,
    version INTEGER NOT NULL, definition TEXT NOT NULL, next_at INTEGER,
    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, deleted_at INTEGER, status_before_delete TEXT
);

CREATE TABLE templates (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL,
    config TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE verified_boot_disks (
    scope TEXT PRIMARY KEY, disk TEXT NOT NULL, source TEXT NOT NULL, verified_at INTEGER NOT NULL
);

CREATE TABLE watches (
    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL, spec TEXT NOT NULL
);
