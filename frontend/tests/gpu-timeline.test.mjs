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
const { GpuTimeline, buildTimelineTicks, pickHorizonHours } =
  await vite.ssrLoadModule("/src/components/GpuTimeline.tsx");
const { getDictionary } = await vite.ssrLoadModule("/src/i18n/dictionary.ts");

const now = "2026-12-18T00:00:00Z";
const eta = (hours) => new Date(Date.parse(now) + hours * 3600000).toISOString();
const pending = {
  job_id: "283",
  owner: { display_name: "Researcher" },
  gpu_count: 2,
  queue_position: 1,
  badges: [],
  walltime_limit_minutes: 120,
  estimated_start_at: eta(93),
};

function render(overrides) {
  const node = {
    node_id: "node-2",
    health: "online",
    queue: [pending],
    gpus: [0, 1].map((index) => ({ index, state: "free" })),
    active_reservations: [],
    running_jobs: [],
    ...overrides,
  };
  return renderToStaticMarkup(
    createElement(GpuTimeline, {
      node,
      referenceTimeIso: now,
      dict: getDictionary("en"),
      onSelect() {},
    }),
  );
}

function buttons(html, id) {
  return [...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)]
    .map((match) => ({
      attrs: match[1],
      text: match[2].replace(/<[^>]+>/g, " ").trim(),
    }))
    .filter(
      (btn) => btn.attrs.includes("#" + id) || btn.text.includes("#" + id),
    );
}

test("dynamic horizon ladder snaps cleanly with integer hour/day ticks and removes manual switcher", () => {
  assert.equal(pickHorizonHours(0, false), 12);
  assert.equal(pickHorizonHours(90, true), 4);
  assert.equal(pickHorizonHours(10 * 60, true), 12);
  assert.equal(pickHorizonHours(26 * 60, true), 36);
  assert.equal(pickHorizonHours(95 * 60, true), 96); // 4d
  assert.equal(pickHorizonHours(400 * 60, true), 480); // 20d (multiple of 4d)

  assert.deepEqual(
    buildTimelineTicks(24, "Now").map((t) => t.label),
    ["Now", "+6h", "+12h", "+18h", "+24h"],
  );
  assert.deepEqual(
    buildTimelineTicks(96, "Now").map((t) => t.label),
    ["Now", "+1d", "+2d", "+3d", "+4d"],
  );

  const html = render({ queue: [], running_jobs: [] });
  assert.doesNotMatch(html, /Timeline horizon/);
  assert.match(html, /\+12h/);
});

test("long ETA projects dynamically onto all lanes while missing ETA stays in unscheduled strip and CPU jobs are excluded", () => {
  const html = render({
    queue: [
      pending,
      { ...pending, job_id: "284", estimated_start_at: null },
      { ...pending, job_id: "285", gpu_count: 0, is_cpu_only: true },
    ],
  });
  // #283 has 93h ETA + 2h duration = 95h -> auto-scales to 4d and places on both GPU lanes
  const projectedBtns = buttons(html, "283");
  assert.equal(projectedBtns.length, 2);
  assert.match(html, /\+4d/);
  // #284 has null ETA -> appears once in unscheduled bottom strip
  const unscheduledBtns = buttons(html, "284");
  assert.equal(unscheduledBtns.length, 1);
  assert.match(html, /Unscheduled/);
  // #285 is CPU-only -> excluded from GPU timeline
  assert.equal(buttons(html, "285").length, 0);
});

test("unavailable lanes and offline nodes never produce partial projections", () => {
  const queue = [{ ...pending, estimated_start_at: eta(4) }];
  for (const props of [
    { queue, gpus: [{ index: 0, state: "free" }] },
    { queue, health: "offline" },
  ]) {
    const html = render(props);
    assert.equal(buttons(html, "283").length, 1);
    assert.match(buttons(html, "283")[0].text, /2 GPU.*~/);
  }
  const inside = render({ queue });
  assert.equal(buttons(inside, "283").length, 2);
});

test("running jobs over 7d do not stretch the dynamic axis and render full-width with overflow cue", () => {
  const longRunning = {
    job_id: "501",
    owner: { display_name: "LongUser" },
    gpu_count: 1,
    qos: "priority",
    badges: ["Interactive Lease"],
    allocated_gpu_indices: [0],
    walltime_limit_minutes: 180 * 1440,
    elapsed_minutes: 0,
    remaining_minutes: 180 * 1440,
  };
  const shortRunning = {
    job_id: "502",
    owner: { display_name: "ShortUser" },
    gpu_count: 1,
    qos: "normal",
    badges: [],
    allocated_gpu_indices: [1],
    walltime_limit_minutes: 360,
    elapsed_minutes: 0,
    remaining_minutes: 360,
  };

  // Mixed 180d + 6h -> axis snaps to 8h (ignoring 180d), 180d fills 100% with overflow arrow
  const mixedHtml = render({
    queue: [],
    running_jobs: [longRunning, shortRunning],
  });
  assert.match(mixedHtml, /\+8h/);
  assert.doesNotMatch(mixedHtml, /\+180d/);
  const longBtn = buttons(mixedHtml, "501")[0];
  assert.ok(longBtn);
  assert.match(longBtn.attrs, /width:100%/);
  assert.match(longBtn.text, /180d →/);
  const shortBtn = buttons(mixedHtml, "502")[0];
  assert.ok(shortBtn);
  assert.match(shortBtn.attrs, /width:75%/);
  assert.doesNotMatch(shortBtn.text, /→/);

  // Only a 180d job -> axis stays at default 12h, job fills 100% with overflow arrow
  const onlyLongHtml = render({
    queue: [],
    running_jobs: [longRunning],
  });
  assert.match(onlyLongHtml, /\+12h/);
  assert.match(buttons(onlyLongHtml, "501")[0].attrs, /width:100%/);

  // Pending job blocked behind a 180d job (ETA 180d) falls into Not on timeline strip
  const blockedPending = {
    ...pending,
    job_id: "503",
    gpu_count: 1,
    estimated_start_at: eta(180 * 24),
  };
  const blockedHtml = render({
    gpus: [{ index: 0, state: "allocated" }],
    running_jobs: [longRunning],
    queue: [blockedPending],
  });
  assert.match(blockedHtml, /\+12h/);
  assert.match(blockedHtml, /Not on timeline/);
  assert.equal(buttons(blockedHtml, "503").length, 1);
});
