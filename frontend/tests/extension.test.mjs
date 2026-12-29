import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { buildSync } from "esbuild";

const { outputFiles } = buildSync({
  entryPoints: [fileURLToPath(new URL("../src/utils/extension.ts", import.meta.url))],
  bundle: true, format: "esm", platform: "node", write: false,
});
const {
  parseExtraTime, exactDuration, extensionPreview, extraTimeAvailable, durationInUnit,
  leaseExtraTimeAvailable, leaseExtensionPreview,
} =
  await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].contents).toString("base64")}`);

test("the unit selector and explicit durations produce whole extra minutes", () => {
  assert.equal(parseExtraTime("7", "d"), 10080);
  assert.equal(parseExtraTime("1.5", "h"), 90);
  assert.equal(parseExtraTime("1小时30分钟", "d"), 90);
  assert.equal(parseExtraTime("2 days 1 hour 5 minutes", "h"), 2945);
  assert.equal(parseExtraTime("1h30m", "m"), 90);
  for (const unit of ["d", "h", "m"]) {
    assert.equal(parseExtraTime(durationInUnit(91, unit), unit), 91);
  }
  for (const invalid of ["", "0", "-1", "2h3h", "1 2", "0.001", "2e3", "3d-2h"]) {
    assert.equal(parseExtraTime(invalid, "h"), null);
  }
  assert.equal(parseExtraTime("1.5", "m"), null);
});

test("deadlines use the original start even when only fifteen minutes remain", () => {
  const job = { state: "running", started_at: new Date(2026, 11, 29, 10, 0).toISOString(),
    walltime_limit_minutes: 120, elapsed_minutes: 105 };
  const result = extensionPreview(job, 60, "zh");
  assert.match(result.before, /12:00/);
  assert.match(result.after, /13:00/);
  for (const patch of [{ state: "pending" }, { started_at: null }]) {
    assert.deepEqual(extensionPreview({ ...job, ...patch }, 60, "en"),
      { timed: false, before: "2h", after: "3h" });
  }
  assert.equal(exactDuration(20080, "en"), "13d 22h 40m");
  assert.equal(exactDuration(0, "zh"), "0 分钟");
  assert.equal(exactDuration(20170, "zh"), "14 天 10 分钟");
});

test("only effective policy and partition caps limit the increase", () => {
  const job = { gpu_count: 1, qos: "long", walltime_limit_minutes: 10000 };
  assert.equal(extraTimeAvailable(job, {}), Infinity);
  assert.equal(extraTimeAvailable({ ...job, walltime_limit_is_finite: false }, {}), 0);
  assert.equal(extraTimeAvailable(job, { long_qos_max_walltime_minutes: 10015 }), 15);
  assert.equal(extraTimeAvailable({ ...job, gpu_count: 0 }, { cpu_partition_max_walltime_minutes: 1440 }), 0);
});

test("interactive lease caps respect null policy limits and CPU partition ceilings", () => {
  const gpuLease = { gpu_count: 1, duration_minutes: 10080 };
  assert.equal(leaseExtraTimeAvailable(gpuLease, { priority_qos_max_walltime_minutes: null }), Infinity);
  assert.equal(leaseExtraTimeAvailable(gpuLease, null), Infinity);
  assert.equal(leaseExtraTimeAvailable(gpuLease, { priority_qos_max_walltime_minutes: 10140 }), 60);
  assert.equal(leaseExtraTimeAvailable(gpuLease, { priority_qos_max_walltime_minutes: 10080 }), 0);

  const cpuLease = { gpu_count: 0, duration_minutes: 1200 };
  assert.equal(
    leaseExtraTimeAvailable(cpuLease, {
      priority_qos_max_walltime_minutes: null,
      cpu_partition_max_walltime_minutes: 1440,
    }),
    240,
  );
  assert.equal(
    leaseExtraTimeAvailable(
      { gpu_count: 0, duration_minutes: 1440 },
      { priority_qos_max_walltime_minutes: null, cpu_partition_max_walltime_minutes: 1440 },
    ),
    0,
  );
});

test("interactive lease previews use ends_at/started_at when running and fall back to total duration", () => {
  const start = new Date(2026, 11, 29, 10, 0);
  const end = new Date(2026, 11, 29, 12, 0);
  const running = {
    state: "running",
    duration_minutes: 120,
    started_at: start.toISOString(),
    ends_at: end.toISOString(),
  };
  const fromEnds = leaseExtensionPreview(running, 90, "zh");
  assert.equal(fromEnds.timed, true);
  assert.match(fromEnds.before, /12:00/);
  assert.match(fromEnds.after, /13:30/);

  const fromStartOnly = leaseExtensionPreview({ ...running, ends_at: null }, 60, "zh");
  assert.equal(fromStartOnly.timed, true);
  assert.match(fromStartOnly.before, /12:00/);
  assert.match(fromStartOnly.after, /13:00/);

  for (const fallback of [
    { ...running, ends_at: null, started_at: null },
    { ...running, state: "queued" },
  ]) {
    assert.deepEqual(leaseExtensionPreview(fallback, 90, "en"), {
      timed: false,
      before: "2h",
      after: "3h 30m",
    });
  }
});
