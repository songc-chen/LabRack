import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { buildSync } from "esbuild";

const { outputFiles } = buildSync({
  stdin: {
    contents: 'export * from "./leaseClient"; export { formatJobError } from "./jobsClient";',
    resolveDir: fileURLToPath(new URL("../src/api/", import.meta.url)),
  },
  bundle: true,
  format: "esm",
  platform: "node",
  write: false,
});
const { fetchLeases, writeLease, safeLoopbackUrl, formatJobError } =
  await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].contents).toString("base64")}`);

test("lease reads and versioned writes stay on the browser's authenticated API", async (t) => {
  const calls = [];
  const lease = { lease_id: "fixture", version: 8 };
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({ path, init });
    return Response.json(init.method === "POST" ? lease : { leases: [lease] });
  });
  assert.deepEqual(await fetchLeases(), { leases: [lease] });
  const request = {
    node_id: "worker", gpu_count: 0, cpu_only: true, duration_minutes: 30, jupyter: true,
  };
  await writeLease(request);
  await writeLease({}, lease, "release");
  assert.deepEqual(calls.map(({ path }) => path), [
    "/api/v1/leases", "/api/v1/leases", "/api/v1/leases/fixture/release",
  ]);
  assert(calls.every(({init}) => init.credentials === "include"));
  assert.deepEqual(JSON.parse(calls[1].init.body), request);
  assert.deepEqual(JSON.parse(calls[2].init.body), { expected_version: 8 });
  const keys = calls.slice(1).map(({ init }) => init.headers.get("Idempotency-Key"));
  assert(keys.every((key) => /^[a-f0-9]{32}$/.test(key)));
  assert.notEqual(...keys);
});

test("scheduler stderr is preserved for authorized principals and hidden on denial", async (t) => {
  const raw_stderr = " first line\nsecond line\n";
  let status = 502;
  t.mock.method(globalThis, "fetch", async () => Response.json(
    { error_code: "SLURM_COMMAND_FAILED", command: "sbatch", exit_code: 1, raw_stderr },
    { status },
  ));
  await assert.rejects(fetchLeases(), (error) => {
    assert.equal(formatJobError(error, ""), `502 SLURM_COMMAND_FAILED sbatch (exit 1)\n${raw_stderr}`);
    return true;
  });
  status = 403;
  await assert.rejects(fetchLeases(), (error) => {
    assert.equal(error.rawStderr, undefined);
    assert.equal(error.command, undefined);
    assert(!formatJobError(error, "").includes("first line"));
    return true;
  });
});

test("only token-free loopback lease URLs become Jupyter links", () => {
  assert.equal(safeLoopbackUrl("http://localhost:21001"), "http://localhost:21001");
  for (const value of [
    "http://localhost:21001/?token=private", "http://localhost:31000",
    "https://remote.example.test", "javascript:void(0)",
  ]) assert.equal(safeLoopbackUrl(value), null);
});
