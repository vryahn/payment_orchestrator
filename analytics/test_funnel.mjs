import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import worker from "./funnel.mjs";

const db = new DatabaseSync(":memory:");
const sql = name => readFileSync(new URL(name, import.meta.url), "utf8");
db.exec(sql("schema.sql"));
const env = { DB: { prepare: query => {
  const statement = db.prepare(query);
  return { run: () => statement.run(), bind: (...args) => ({ run: () => statement.run(...args) }) };
} } };
const demo = "https://orchestrator.vryahn.com", site = "https://vryahn.com";
async function post(origin, body, query = "", extra = {}) {
  const headers = { Origin: origin, "Content-Type": "application/x-www-form-urlencoded", ...extra };
  const request = new Request(demo + "/api/funnel" + query, { method: "POST", headers, body });
  const response = await worker.fetch(request, env);
  if (response.status === 204) assert.equal(response.headers.get("Access-Control-Allow-Origin"), origin);
  return response.status;
}
assert.equal(await post(site, "event=case_view"), 204);
assert.equal(await post(demo, "event=demo_open&action=case"), 204);
for (const action of ["first_scenario", "first_exit"]) {
  assert.equal(await post(demo, "event=journey_step&action=" + action), 204);
}
for (const [origin, body] of [
  [demo, "event=scenario_complete&scenario=1&action=retry"], [demo, "event=repo_click&action=demo"],
  [site, "event=repo_click&action=case"], [site, "event=contact_click&action=copy_email"]
]) assert.equal(await post(origin, body, "?sample=verification"), 204);
await Promise.all(Array.from({ length: 8 }, () => post(demo, "event=demo_open&action=direct")));
for (const body of ["event=demo_open&action=other", "event=demo_open&email=a", "event=case_view",
    "event=repo_click&event=repo_click&action=demo", "event=scenario_complete&action=retry&scenario=9", "x".repeat(170)]) {
  assert.equal(await post(demo, body), 400);
}
assert.equal(await post(site, "event=case_view", "?source=elsewhere"), 400);
assert.equal(await post(site, "event=case_view", "", {"Content-Type":"text/plain"}), 415);
assert.equal(await post("https://example.org", "event=case_view"), 403);
for (const setting of [{ DNT: "1" }, { "Sec-GPC": "1" }]) assert.equal(await post(site, "event=case_view", "", setting), 204);
const report = db.prepare(sql("report.sql")).get();
assert.deepEqual(Object.values(report), [1, 1, 1, 1, 8, 100, 100]);
assert.equal(db.prepare("SELECT sum(n) AS n FROM funnel WHERE sample='verification'").get().n, 4);
db.exec("INSERT INTO funnel VALUES(date('now','-90 days'),'traffic','case_view','','',1)");
await worker.scheduled(null, env);
assert.equal(db.prepare("SELECT count(*) AS n FROM funnel WHERE day<date('now')").get().n, 0);
console.log("Funnel ingestion, isolation, privacy signals, report and retention passed.");
