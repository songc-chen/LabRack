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
  fetchAdminUsageSummary,
  fetchAdminUsageUserDetail,
} = await vite.ssrLoadModule("/src/api/adminClient.ts");
const {
  AdminUsageOverview,
  buildUsageGradeTooltip,
  formatFullDateTime,
  formatUsageHours,
  formatUsageMinutes,
  formatUsagePct,
  formatUsageTimeRange,
} = await vite.ssrLoadModule("/src/components/AdminUsageOverview.tsx");
const { getDictionary } = await vite.ssrLoadModule("/src/i18n/dictionary.ts");

const SAMPLE_THRESHOLDS = {
  min_sample_jobs: 3,
  gpu_util_healthy_pct: 50,
  gpu_util_watch_pct: 20,
  over_req_healthy_pct: 20,
  over_req_watch_pct: 50,
  over_req_min_walltime_hours: 24,
  over_req_max_fill_pct: 20,
};

const SAMPLE_SUMMARY = {
  generated_at: "2026-12-22T04:30:00Z",
  window_days: 14,
  workload: "all",
  thresholds: SAMPLE_THRESHOLDS,
  unavailable_node_ids: ["node-2"],
  users: [
    {
      user_id: "zhangwei",
      display_name: "Zhang Wei",
      grade: "red",
      grade_reasons: ["low_gpu_util", "high_over_request"],
      qualifying_job_count: 24,
      gpu_job_count: 24,
      cpu_job_count: 0,
      completed_job_count: 24,
      gpu_hours: 64.2,
      cpu_core_hours: 920.0,
      avg_gpu_util_pct: 14.2,
      active_gpu_ratio_pct: 20.1,
      avg_vram_pct: 13.3,
      gpu_metrics_job_count: 22,
      avg_cpu_util_pct: 17.2,
      median_walltime_fill_pct: 4.8,
      severe_over_req_count: 15,
      severe_over_req_total: 24,
      severe_over_req_pct: 62.5,
    },
    {
      user_id: "bob",
      display_name: "Bob",
      grade: "green",
      grade_reasons: [],
      qualifying_job_count: 14,
      gpu_job_count: 0,
      cpu_job_count: 14,
      completed_job_count: 14,
      gpu_hours: 0,
      cpu_core_hours: 2640.0,
      avg_gpu_util_pct: null,
      active_gpu_ratio_pct: null,
      avg_vram_pct: null,
      gpu_metrics_job_count: 0,
      avg_cpu_util_pct: 78.4,
      median_walltime_fill_pct: 68.8,
      severe_over_req_count: 0,
      severe_over_req_total: 14,
      severe_over_req_pct: 0.0,
    },
  ],
};

const SAMPLE_DETAIL = {
  generated_at: "2026-12-22T04:30:00Z",
  window_days: 14,
  workload: "all",
  unavailable_node_ids: ["node-2"],
  summary: SAMPLE_SUMMARY.users[0],
  jobs: [
    {
      node_id: "node-3",
      job_id: "429",
      workload_type: "gpu",
      partition: "main",
      qos: "normal",
      state: "RUNNING",
      gpu_count: 1,
      gpu_model: "RTX 6000D",
      cpus_allocated: 16,
      timelimit_minutes: 4320,
      elapsed_minutes: 135,
      walltime_fill_pct: 3.1,
      is_severe_over_request: false,
      avg_gpu_util_pct: 8.4,
      active_gpu_ratio_pct: 12.0,
      avg_vram_used_gb: 9.2,
      vram_total_gb: 86.0,
      avg_vram_pct: 10.7,
      avg_cpu_util_pct: null,
      effective_cpu_cores: null,
      max_rss_gb: null,
      submit_line: "sbatch --gres=gpu:1 --time=72:00:00 scripts/train_v2.sh",
      started_at: "2026-12-22T04:10:00Z",
      ended_at: null,
    },
    {
      node_id: "node-3",
      job_id: "418",
      workload_type: "gpu",
      partition: "main",
      qos: "normal",
      state: "COMPLETED",
      gpu_count: 2,
      gpu_model: "RTX 6000D",
      cpus_allocated: 24,
      timelimit_minutes: 4320,
      elapsed_minutes: 14.5,
      walltime_fill_pct: 0.3,
      is_severe_over_request: true,
      avg_gpu_util_pct: null,
      active_gpu_ratio_pct: null,
      avg_vram_used_gb: null,
      vram_total_gb: null,
      avg_vram_pct: null,
      avg_cpu_util_pct: 14.5,
      effective_cpu_cores: 3.5,
      max_rss_gb: 11.2,
      submit_line: "sbatch --gres=gpu:2 --time=72:00:00 scripts/debug_eval.sh",
      started_at: "2026-12-21T14:10:00Z",
      ended_at: "2026-12-21T14:24:30Z",
    },
  ],
};

test("admin usage client queries frozen v1 contract endpoints with credentials and surfaces 403", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({ path, init });
    if (String(path).includes("forbidden")) {
      return Response.json({ detail: "Admin required" }, { status: 403 });
    }
    return Response.json(
      String(path).includes("/usage/") ? SAMPLE_DETAIL : SAMPLE_SUMMARY,
    );
  });

  const summary = await fetchAdminUsageSummary(14, "all");
  assert.equal(summary.users.length, 2);
  const detail = await fetchAdminUsageUserDetail("alice/lab", 30, "gpu");
  assert.equal(detail.jobs.length, 2);

  assert.deepEqual(
    calls.map((c) => c.path),
    [
      "/api/v1/admin/usage?days=14&workload=all",
      "/api/v1/admin/usage/alice%2Flab?days=30&workload=gpu",
    ],
  );
  assert(calls.every((c) => c.init.credentials === "include"));

  await assert.rejects(fetchAdminUsageUserDetail("forbidden", 7, "cpu"), (err) => {
    assert(err instanceof AdminApiError);
    assert.equal(err.status, 403);
    assert.equal(err.message, "Admin required");
    return true;
  });
});

test("usage formatters render null as em-dash and include full year in timestamps", () => {
  assert.equal(formatUsagePct(null), "—");
  assert.equal(formatUsagePct(84.6), "85%");
  assert.equal(formatUsageHours(0), "—");
  assert.equal(formatUsageHours(64.2), "64.2");
  assert.equal(formatUsageHours(142.5), "143");
  assert.equal(formatUsageMinutes(null), "—");
  assert.equal(formatUsageMinutes(45), "45m");
  assert.equal(formatUsageMinutes(180), "3h");
  assert.equal(formatUsageMinutes(95), "1h 35m");

  assert.match(formatFullDateTime("2026-12-22T10:15:00Z"), /^2026-\d{2}-\d{2} \d{2}:\d{2}$/);
  assert.equal(formatFullDateTime(null), "—");
  assert.match(
    formatUsageTimeRange("2026-12-22T10:15:00Z", null, "RUNNING", "Running"),
    /^2026-\d{2}-\d{2} \d{2}:\d{2} → Running$/,
  );

  const zh = getDictionary("zh");
  const tip = buildUsageGradeTooltip(SAMPLE_SUMMARY.users[0], SAMPLE_THRESHOLDS, zh);
  assert.match(tip, /20%/);
  assert.match(tip, /50%/);
});

test("AdminUsageOverview renders bilingual split layout, null em-dashes, outage pill, and SubmitLine drill-down", () => {
  for (const locale of ["en", "zh"]) {
    const dict = getDictionary(locale);
    const html = renderToStaticMarkup(
      createElement(AdminUsageOverview, {
        dict,
        initialSummary: SAMPLE_SUMMARY,
        initialDetail: SAMPLE_DETAIL,
      }),
    );
    assert.match(html, new RegExp(dict.adminUsageTitle));
    assert.match(html, /node-2/);
    assert.match(html, /Zhang Wei/);
    // Redundant user_id handle should not appear beside display_name in summary rows.
    assert.doesNotMatch(html, />zhangwei</);
    // Null metrics and CPU-only GPU hours render honestly as em-dash.
    assert.match(html, /—/);
    // Both running and completed state labels render clearly in drill-down.
    assert.match(html, new RegExp(dict.adminUsageJobStateRunning));
    assert.match(html, new RegExp(dict.adminUsageJobStateCompleted));
    // Over-request pill and SubmitLine command appear in per-user drill-down.
    assert.match(html, new RegExp(dict.adminUsageJobOverReqBadge));
    assert.match(html, /scripts\/train_v2\.sh/);
    assert.match(html, /scripts\/debug_eval\.sh/);
    // Full year renders in job time ranges.
    assert.match(html, /2026-/);
  }
});
