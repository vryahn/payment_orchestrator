// Only anonymous daily counts are written. The operator reads D1 with their own account.
const portfolio = "https://vryahn.com";
const demo = "https://orchestrator.vryahn.com";
const nextActions = ["route", "retry", "wait", "authenticate", "change_channel", "stop", "review"];

function allowed(origin, event, scenario, action) {
  switch (event) {
    case "case_view":
      return origin === portfolio && !scenario && !action;
    case "demo_open":
      return origin === demo && !scenario && ["case", "direct"].includes(action);
    case "scenario_complete":
      return origin === demo && /^[1-8]$/.test(scenario) && nextActions.includes(action);
    case "journey_step":
      return origin === demo && !scenario && ["first_scenario", "first_exit"].includes(action);
    case "repo_click":
      return !scenario && action === (origin === portfolio ? "case" : "demo");
    case "contact_click":
      return !scenario && ["email", "linkedin", "whatsapp", "copy_email"].includes(action);
    default:
      return false;
  }
}

async function readForm(request) {
  if (!request.body || Number(request.headers.get("Content-Length")) > 160) return null;
  const reader = request.body.getReader();
  const bytes = [];
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    if (bytes.length + value.length > 160) {
      await reader.cancel();
      return null;
    }
    bytes.push(...value);
  }
  const form = new URLSearchParams(new TextDecoder().decode(new Uint8Array(bytes)));
  for (const [key, value] of form) {
    if (!["event", "scenario", "action"].includes(key) || !value || form.getAll(key).length !== 1) return null;
  }
  return form;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/api/funnel") return new Response(null, { status: 404 });
    const origin = request.headers.get("Origin");
    if (![portfolio, demo].includes(origin)) return new Response(null, { status: 403 });
    const headers = { "Access-Control-Allow-Origin": origin, "Cache-Control": "no-store", Vary: "Origin" };
    const reply = status => new Response(null, { status, headers });
    if (request.method !== "POST") return reply(405);
    if (request.headers.get("Sec-GPC") === "1" || request.headers.get("DNT") === "1") return reply(204);
    const query = [...url.searchParams];
    if (query.length && (query.length !== 1 || query[0][0] !== "sample" || query[0][1] !== "verification")) return reply(400);
    if (request.headers.get("Content-Type")?.split(";")[0].trim() !== "application/x-www-form-urlencoded") return reply(415);
    const form = await readForm(request);
    if (!form) return reply(400);
    const event = form.get("event");
    const scenario = form.get("scenario") || "";
    const action = form.get("action") || "";
    if (!allowed(origin, event, scenario, action)) return reply(400);
    try {
      await env.DB.prepare(
        "INSERT INTO funnel(day,sample,event,scenario,action,n) VALUES(date('now'),?1,?2,?3,?4,1) " +
        "ON CONFLICT(day,sample,event,scenario,action) DO UPDATE SET n=n+1"
      ).bind(query.length ? "verification" : "traffic", event, scenario, action).run();
    } catch {
      return reply(503);
    }
    return reply(204);
  },
  async scheduled(_event, env) {
    await env.DB.prepare("DELETE FROM funnel WHERE day < date('now','-89 days')").run();
  }
};
