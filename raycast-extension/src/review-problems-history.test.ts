import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { transformSync } from "esbuild";
import type { JobsSnapshot } from "./types";

test("review activity renders every completed job returned by the backend", () => {
  const source = readFileSync("src/review-problems.tsx", "utf8");
  const completedJobs = source.match(/const recentJobs = ([^;]+);/)?.[1] || "";

  assert.match(completedJobs, /filter\(\(job\) => job\.status === "complete"\)/);
  assert.doesNotMatch(completedJobs, /slice\(/);
});

test("activity loads all history in bounded batches, reuses revisions and refreshes changed details", async () => {
  const source = readFileSync("src/backend.ts", "utf8")
    .replace(/import .* from ".\/runtime";/, "const { backendCommand } = host;")
    .replace(/import .* from ".\/playlist-update-model";/, "");
  const compiled = transformSync(source, { loader: "ts", format: "cjs" }).code;
  const module = { exports: {} as typeof import("./backend") };
  const history = Array.from({ length: 1000 }, (_, i) => [String(i), "original"]);
  const batches: string[][] = [];
  new Function("module", "exports", "host", compiled)(module, module.exports, {
    backendCommand: async ([action, ...ids]: string[]) => {
      const snapshot = { jobs: [], history, managedRoot: "/fixture" };
      if (action === "activity-json") {
        assert.deepEqual(ids, ["--indexed"]);
        return JSON.stringify({ jobs: snapshot });
      }
      if (action === "jobs-json") {
        assert.deepEqual(ids, ["--pending-only"]);
        return JSON.stringify({ ...snapshot, history: history.slice(-1) });
      }
      assert.equal(action, "job-details-json");
      assert.ok(ids.length <= 256);
      batches.push(ids);
      return JSON.stringify(
        ids.slice(0, 180).map((jobId) => ({ jobId, status: "complete", updatedAt: history[Number(jobId)][1] })),
      );
    },
  });
  const refresh = async (previous?: JobsSnapshot) => (await module.exports.loadActivity(undefined, previous)).jobs;
  const first = await refresh();
  assert.deepEqual(
    first.jobs.map((job) => job.jobId),
    history.map(([id]) => id),
  );
  batches.length = 0;
  const second = await refresh(first);
  assert.equal(batches.length, 0);
  assert.equal(second.jobs[0], first.jobs[0]);
  history[5][1] = "changed";
  const third = await refresh(second);
  assert.deepEqual(batches, [["5"]]);
  assert.equal(third.jobs[5].updatedAt, "changed");
  const pending = await module.exports.loadJobs();
  assert.deepEqual(
    pending.pendingNotifications.map((job) => job.jobId),
    ["999"],
  );
});
