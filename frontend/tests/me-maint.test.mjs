import assert from "node:assert/strict";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const vite = await createServer({
  root: fileURLToPath(new URL("../", import.meta.url)),
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
});
after(() => vite.close());

const {
  AdminApiError,
  createNodeMaintenance,
  deleteNodeMaintenance,
} = await vite.ssrLoadModule("/src/api/adminClient.ts");
const {
  defaultMaintenanceStartLocal,
  formatMaintenanceRange,
  validateMaintenanceInput,
} = await vite.ssrLoadModule("/src/components/AdminMaintenanceModals.tsx");
const {
  AdminUsageOverview,
  formatUsageTimeRange,
} = await vite.ssrLoadModule("/src/components/AdminUsageOverview.tsx");
const {
  CompletedHistoryCard,
  formatCompletedTimeSpan,
  isCompletedOverRequestFlagged,
} = await vite.ssrLoadModule("/src/components/CompletedHistoryCard.tsx");
const { getDictionary } = await vite.ssrLoadModule("/src/i18n/dictionary.ts");

test("maintenance admin client hits frozen POST/DELETE endpoints with credentials and surfaces 409/403", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({ path: String(path), init });
    if (String(path).includes("conflict-node")) {
      return Response.json(
        { detail: "Node already has an active LabRack maintenance window" },
        { status: 409 },
      );
    }
    if (String(path).includes("foreign_res")) {
      return Response.json(
        { detail: "Refusing to delete non-LabRack reservation" },
        { status: 403 },
      );
    }
    if (init.method === "DELETE") {
      return Response.json({
        node_id: "node-3",
        reservation_name: "labrack_maint_node3_202612240100",
        action: "delete",
        audit_id: "aud-del-1",
        message: "Cancelled maintenance window.",
      });
    }
    return Response.json({
      node_id: "node-3",
      action: "create",
      maintenance_window: {
        reservation_name: "labrack_maint_node3_202612240100",
        node_id: "node-3",
        start_time: "2026-12-24T01:00:00Z",
        end_time: "2026-12-24T03:00:00Z",
        duration_minutes: 120,
        state: "INACTIVE",
        reason: "C1/C2 Slurm cutover",
        flags: ["MAINT", "IGNORE_JOBS"],
        is_labrack_managed: true,
      },
      audit_id: "aud-crt-1",
      message: "Scheduled maintenance window.",
    });
  });

  const created = await createNodeMaintenance("node-3", {
    start_time: "2026-12-24T01:00:00Z",
    duration_minutes: 120,
    reason: "C1/C2 Slurm cutover",
  });
  assert.equal(created.action, "create");
  assert.equal(
    created.maintenance_window.reservation_name,
    "labrack_maint_node3_202612240100",
  );

  const deleted = await deleteNodeMaintenance(
    "node-3",
    "labrack_maint_node3_202612240100",
  );
  assert.equal(deleted.action, "delete");

  assert.deepEqual(
    calls.map((c) => [c.init.method, c.path]),
    [
      ["POST", "/api/v1/admin/nodes/node-3/maintenance"],
      [
        "DELETE",
        "/api/v1/admin/nodes/node-3/maintenance/labrack_maint_node3_202612240100",
      ],
    ],
  );
  assert(calls.every((c) => c.init.credentials === "include"));

  await assert.rejects(
    createNodeMaintenance("conflict-node", {
      start_time: "2026-12-24T01:00:00Z",
      duration_minutes: 60,
      reason: "Upgrade",
    }),
    (err) => err instanceof AdminApiError && err.status === 409,
  );

  await assert.rejects(
    deleteNodeMaintenance("node-2", "foreign_res"),
    (err) => err instanceof AdminApiError && err.status === 403,
  );
});

test("maintenance validation enforces future start, 15m..7d duration, and single-line reason", () => {
  const dict = getDictionary("en");
  const nowMs = Date.parse("2026-12-22T08:00:00Z");

  // Past timestamp rejected
  const past = validateMaintenanceInput(
    "2026-12-22T07:00:00Z",
    120,
    "Driver update",
    dict,
    nowMs,
  );
  assert.equal(past.ok, false);

  // Out-of-range durations rejected
  assert.equal(
    validateMaintenanceInput("2026-12-24T01:00:00Z", 10, "Short", dict, nowMs)
      .ok,
    false,
  );
  assert.equal(
    validateMaintenanceInput(
      "2026-12-24T01:00:00Z",
      10081,
      "Too long",
      dict,
      nowMs,
    ).ok,
    false,
  );

  // Empty reason rejected
  assert.equal(
    validateMaintenanceInput("2026-12-24T01:00:00Z", 120, "   \n ", dict, nowMs)
      .ok,
    false,
  );

  // Valid payload sanitizes newlines into single line and outputs UTC ISO-8601
  const valid = validateMaintenanceInput(
    "2026-12-24T01:00:00Z",
    120,
    "C1/C2\nSlurm cutover",
    dict,
    nowMs,
  );
  assert.equal(valid.ok, true);
  assert.equal(valid.payload.duration_minutes, 120);
  assert.equal(valid.payload.reason, "C1/C2 Slurm cutover");
  assert.match(valid.payload.start_time, /^2026-12-24T\d{2}:\d{2}:00\.000Z$/);

  assert.match(
    formatMaintenanceRange("2026-12-24T01:00:00Z", "2026-12-24T03:00:00Z"),
    /^2026-12-24 \d{2}:\d{2} → \d{2}:\d{2}$/,
  );

  const suggested = defaultMaintenanceStartLocal(
    {
      node_id: "node-1",
      display_name: "Workstation 01",
      slurm_state: "MIXED",
      drain_reason: null,
      gpu_count: 4,
      running_jobs: [{}],
      estimated_drain_finish_at: "2026-12-22T11:02:00Z",
      estimated_drain_minutes: 182,
    },
    nowMs,
  );
  assert.match(suggested, /^2026-12-22T\d{2}:\d{2}$/);
});

test("CompletedHistoryCard enforces interactive guard, click-to-expand metrics, and honest null em-dashes in EN and ZH", () => {
  const overReqGpuJob = {
    job_id: "277",
    node_id: "node-3",
    local_username: "alice",
    state: "completed",
    qos: "normal",
    gpu_count: 1,
    cpus: 24,
    mem_gb: 46,
    walltime_limit_minutes: 4320,
    elapsed_minutes: 18,
    submitted_at: "2026-12-20T00:55:00Z",
    started_at: "2026-12-20T01:00:00Z",
    ended_at: "2026-12-20T01:18:00Z",
    reservation_name: null,
    work_dir: "/home/alice/exp",
    script_path: "scripts/train_lora.sh",
    command: "--epochs 10",
    template_id: "tpl-1",
    is_interactive: false,
    gpu_model: "RTX 6000D",
    walltime_fill_pct: 0.4,
    is_severe_over_request: true,
    avg_gpu_util_pct: 76.5,
    active_gpu_ratio_pct: 85.0,
    avg_vram_used_gb: 45.6,
    vram_total_gb: 86.0,
    avg_vram_pct: 53.0,
    avg_cpu_util_pct: 35.0,
    effective_cpu_cores: 8.4,
    max_rss_gb: 18.2,
  };

  const interactiveJob = {
    ...overReqGpuJob,
    job_id: "269",
    qos: "dev",
    is_interactive: true,
    is_severe_over_request: true, // Guard must suppress over-request badge even if backend mis-sets it
  };

  const cpuOnlyNullEndedJob = {
    ...overReqGpuJob,
    job_id: "261",
    gpu_count: 0,
    cpus: 16,
    gpu_model: null,
    ended_at: null,
    is_severe_over_request: false,
    avg_gpu_util_pct: null,
    active_gpu_ratio_pct: null,
    avg_vram_used_gb: null,
    vram_total_gb: null,
    avg_vram_pct: null,
    avg_cpu_util_pct: 81.3,
    effective_cpu_cores: 13.0,
    max_rss_gb: 41.6,
    walltime_fill_pct: 62.5,
  };

  assert.equal(isCompletedOverRequestFlagged(overReqGpuJob), true);
  assert.equal(isCompletedOverRequestFlagged(interactiveJob), false);

  for (const locale of ["en", "zh"]) {
    const dict = getDictionary(locale);

    // Completed job without ended_at never prints "→ Running"
    const span = formatCompletedTimeSpan(cpuOnlyNullEndedJob, dict);
    assert.doesNotMatch(span, new RegExp(dict.adminUsageJobStateRunning));
    assert.doesNotMatch(
      formatUsageTimeRange(
        "2026-12-20T01:00:00Z",
        null,
        "COMPLETED",
        dict.adminUsageJobStateRunning,
      ),
      new RegExp(dict.adminUsageJobStateRunning),
    );

    // Collapsed A1 state hides the 5-metric grid while keeping Over-requested badge & command
    const collapsedHtml = renderToStaticMarkup(
      createElement(CompletedHistoryCard, {
        job: overReqGpuJob,
        badge: { tone: "green", label: dict.stateCompleted },
        commandPreview: "scripts/train_lora.sh --epochs 10",
        expanded: false,
        dict,
        onToggle: () => {},
      }),
    );
    assert.match(collapsedHtml, /#277/);
    assert.match(collapsedHtml, new RegExp(dict.adminUsageJobOverReqBadge));
    assert.doesNotMatch(collapsedHtml, /45\.6\/86G/);

    // Expanded A1 state renders all 5 self-reflection metrics
    const expandedHtml = renderToStaticMarkup(
      createElement(CompletedHistoryCard, {
        job: overReqGpuJob,
        badge: { tone: "green", label: dict.stateCompleted },
        commandPreview: "scripts/train_lora.sh --epochs 10",
        expanded: true,
        dict,
        onToggle: () => {},
      }),
    );
    assert.match(expandedHtml, /77%/);
    assert.match(expandedHtml, /85%/);
    assert.match(expandedHtml, /45\.6\/86G/);
    assert.match(expandedHtml, /35%/);
    assert.match(expandedHtml, /18m\/72h/);

    // Interactive job never displays Over-requested badge
    const interactiveHtml = renderToStaticMarkup(
      createElement(CompletedHistoryCard, {
        job: interactiveJob,
        badge: { tone: "green", label: dict.stateCompleted },
        commandPreview: "labrack-interactive",
        expanded: true,
        dict,
        onToggle: () => {},
      }),
    );
    assert.doesNotMatch(
      interactiveHtml,
      new RegExp(dict.adminUsageJobOverReqBadge),
    );
    assert.match(interactiveHtml, new RegExp(dict.meHistoryInteractiveBadge));

    // CPU-only job shows localized CPU spec and honest em-dashes for null GPU metrics
    const cpuHtml = renderToStaticMarkup(
      createElement(CompletedHistoryCard, {
        job: cpuOnlyNullEndedJob,
        badge: { tone: "green", label: dict.stateCompleted },
        commandPreview: "scripts/build_shards.py",
        expanded: true,
        dict,
        onToggle: () => {},
      }),
    );
    assert.match(cpuHtml, new RegExp(dict.adminUsageCpuOnlySpec(16)));
    assert.match(cpuHtml, /—/);
    assert.match(cpuHtml, /81%/);
  }
});

test("AdminUsageOverview uses localized CPU-only spec and >=11px typography", () => {
  const zh = getDictionary("zh");
  const html = renderToStaticMarkup(
    createElement(AdminUsageOverview, {
      dict: zh,
      initialSummary: {
        generated_at: "2026-12-22T04:30:00Z",
        window_days: 14,
        workload: "cpu",
        thresholds: {
          min_sample_jobs: 3,
          gpu_util_healthy_pct: 50,
          gpu_util_watch_pct: 20,
          over_req_healthy_pct: 20,
          over_req_watch_pct: 50,
          over_req_min_walltime_hours: 24,
          over_req_max_fill_pct: 20,
        },
        unavailable_node_ids: [],
        users: [
          {
            user_id: "bob",
            display_name: "Bob",
            grade: "green",
            grade_reasons: [],
            qualifying_job_count: 5,
            gpu_job_count: 0,
            cpu_job_count: 5,
            completed_job_count: 5,
            gpu_hours: 0,
            cpu_core_hours: 320,
            avg_gpu_util_pct: null,
            active_gpu_ratio_pct: null,
            avg_vram_pct: null,
            gpu_metrics_job_count: 0,
            avg_cpu_util_pct: 78,
            median_walltime_fill_pct: 70,
            severe_over_req_count: 0,
            severe_over_req_total: 5,
            severe_over_req_pct: 0,
          },
        ],
      },
      initialDetail: {
        generated_at: "2026-12-22T04:30:00Z",
        window_days: 14,
        workload: "cpu",
        unavailable_node_ids: [],
        summary: {
          user_id: "bob",
          display_name: "Bob",
          grade: "green",
          grade_reasons: [],
          qualifying_job_count: 5,
          gpu_job_count: 0,
          cpu_job_count: 5,
          completed_job_count: 5,
          gpu_hours: 0,
          cpu_core_hours: 320,
          avg_gpu_util_pct: null,
          active_gpu_ratio_pct: null,
          avg_vram_pct: null,
          gpu_metrics_job_count: 0,
          avg_cpu_util_pct: 78,
          median_walltime_fill_pct: 70,
          severe_over_req_count: 0,
          severe_over_req_total: 5,
          severe_over_req_pct: 0,
        },
        jobs: [
          {
            node_id: "node-2",
            job_id: "501",
            workload_type: "cpu",
            partition: "cpu",
            qos: "normal",
            state: "COMPLETED",
            gpu_count: 0,
            gpu_model: null,
            cpus_allocated: 16,
            timelimit_minutes: 240,
            elapsed_minutes: 168,
            walltime_fill_pct: 70,
            is_severe_over_request: false,
            avg_gpu_util_pct: null,
            active_gpu_ratio_pct: null,
            avg_vram_used_gb: null,
            vram_total_gb: null,
            avg_vram_pct: null,
            avg_cpu_util_pct: 78,
            effective_cpu_cores: 12.5,
            max_rss_gb: 34.2,
            submit_line: "sbatch --partition=cpu --cpus-per-task=16 preprocess.sh",
            started_at: "2026-12-21T09:00:00Z",
            ended_at: "2026-12-21T11:48:00Z",
          },
        ],
      },
    }),
  );

  assert.match(html, /16 核 CPU/);
  assert.doesNotMatch(html, /text-\[10(?:\.5)?px\]/);
});
