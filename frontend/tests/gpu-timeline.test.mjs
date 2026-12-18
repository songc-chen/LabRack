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
const { GpuTimeline } = await vite.ssrLoadModule("/src/components/GpuTimeline.tsx");
const { getDictionary } = await vite.ssrLoadModule("/src/i18n/dictionary.ts");

const now = "2026-12-18T00:00:00Z";
const eta = (hours) => new Date(Date.parse(now) + hours * 3600000).toISOString();
const pending = {
  job_id: "283", owner: { display_name: "Researcher" }, gpu_count: 2,
  queue_position: 1, badges: [], walltime_limit_minutes: 120, estimated_start_at: eta(93),
};

function render(overrides) {
  const node = {
    node_id: "node-2", health: "online", queue: [pending],
    gpus: [0, 1].map((index) => ({ index, state: "free" })),
    active_reservations: [], running_jobs: [], ...overrides,
  };
  return renderToStaticMarkup(createElement(GpuTimeline, {
    node, referenceTimeIso: now, dict: getDictionary("en"), onSelect() {},
  }));
}

function buttons(html, id) {
  return [...html.matchAll(/<button\b[^>]*>([\s\S]*?)<\/button>/g)]
    .map((match) => match[1].replace(/<[^>]+>/g, " "))
    .filter((text) => text.includes("#" + id));
}

test("a long ETA and a missing ETA remain visible without duplicating CPU jobs", () => {
  const html = render({ queue: [
    pending, { ...pending, job_id: "284", estimated_start_at: null },
    { ...pending, job_id: "285", gpu_count: 0, is_cpu_only: true },
  ] });
  const chips = buttons(html, "283");
  assert.equal(chips.length, 1);
  assert.match(chips[0], /Researcher.*2 GPU.*#1.*~3d 21h/);
  assert.equal(buttons(html, "284").length, 1);
  assert.equal(buttons(html, "285").length, 0);
});

test("the 24-hour boundary and unavailable lanes never produce partial projections", () => {
  const queue = [{ ...pending, estimated_start_at: eta(4) }];
  const busy = { ...pending, job_id: "278", allocated_gpu_indices: [1], remaining_minutes: 1440 };
  for (const props of [
    { queue: [{ ...pending, estimated_start_at: eta(24) }] },
    { queue, running_jobs: [busy] },
    { queue, gpus: [{ index: 0, state: "free" }] },
    { queue, health: "offline" },
  ]) {
    const html = render(props);
    assert.equal(buttons(html, "283").length, 1);
    assert.match(buttons(html, "283")[0], /2 GPU.*~/);
    assert.doesNotMatch(html, /title="#283/);
  }
  const inside = render({ queue });
  assert.equal(buttons(inside, "283").length, 2);
  assert.equal(inside.match(/title="#283/g)?.length, 2);
});
