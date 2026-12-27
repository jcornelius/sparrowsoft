// Receives the sparrowsoft.co contact form and emails it to env.TO.
// The page posts here with fetch (JSON reply) or as a plain form post
// when JavaScript is off (303 redirect to the thanks or error page).

const FIELDS = [
  { key: "name", label: "Name", max: 120, required: true },
  { key: "company", label: "Company", max: 160 },
  { key: "email", label: "Email", max: 254, required: true },
  { key: "phone", label: "Daytime phone", max: 40 },
  { key: "website", label: "Website", max: 300 },
  { key: "revenue", label: "Annual revenue", max: 40, required: true },
  { key: "message", label: "What are you working on?", max: 5000, required: true },
  { key: "source", label: "Sent from", max: 60 },
];

const EMAIL_RE = /^[^\s@<>,;"]+@[^\s@<>,;"]+\.[^\s@<>,;"]+$/;

export default {
  async fetch(request, env) {
    const origin = request.headers.get("Origin");
    const allowed = (env.ALLOWED_ORIGINS || "").split(",").map((s) => s.trim()).filter(Boolean);
    const originOk = !origin || allowed.includes(origin);
    const cors = originOk && origin
      ? { "Access-Control-Allow-Origin": origin, "Vary": "Origin" }
      : {};

    if (request.method === "OPTIONS") {
      if (!originOk) return new Response(null, { status: 403 });
      return new Response(null, {
        status: 204,
        headers: {
          ...cors,
          "Access-Control-Allow-Methods": "POST, OPTIONS",
          "Access-Control-Allow-Headers": "Accept, Content-Type",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    if (request.method !== "POST") {
      return new Response("Not found", { status: 404 });
    }

    const wantsJson = (request.headers.get("Accept") || "").includes("application/json");
    const reply = (status, body) => wantsJson
      ? Response.json(body, { status, headers: cors })
      : Response.redirect(body.ok ? env.THANKS_URL : env.ERROR_URL, 303);

    if (!originOk) return reply(403, { ok: false, error: "origin" });

    let form;
    try {
      form = await request.formData();
    } catch {
      return reply(400, { ok: false, error: "bad_request" });
    }

    // Honeypot: people never see this field, bots fill it in. Pretend it worked.
    if (String(form.get("nickname") || "").trim()) return reply(200, { ok: true });

    const data = {};
    const missing = [];
    for (const f of FIELDS) {
      const value = String(form.get(f.key) || "").trim().slice(0, f.max);
      data[f.key] = value;
      if (f.required && !value) missing.push(f.key);
    }
    if (missing.length) return reply(422, { ok: false, error: "missing", fields: missing });
    if (!EMAIL_RE.test(data.email)) return reply(422, { ok: false, error: "email", fields: ["email"] });

    // Last check before sending, so a typo in a field doesn't use up the token.
    if (env.TURNSTILE_SECRET) {
      const human = await verifyTurnstile(form.get("cf-turnstile-response"), request, env);
      if (!human) return reply(403, { ok: false, error: "turnstile" });
    }

    const oneLine = (s) => s.replace(/[\r\n]+/g, " ");
    const subject = oneLine(`New inquiry from ${data.name}${data.company ? ` (${data.company})` : ""}${data.revenue ? `, ${data.revenue}` : ""}`);

    const text = FIELDS
      .map((f) => `${f.label}${f.label.endsWith("?") ? "" : ":"}\n${data[f.key] || "(not given)"}`)
      .join("\n\n") + "\n\nReply to this email to answer them directly.\n";

    const rows = FIELDS.filter((f) => f.key !== "message").map((f) => {
      const v = data[f.key];
      let cell = v ? escapeHtml(v) : '<span style="color:#999">Not given</span>';
      if (v && f.key === "email") cell = `<a href="mailto:${escapeHtml(v)}">${escapeHtml(v)}</a>`;
      if (v && f.key === "website") {
        const url = /^https?:\/\//i.test(v) ? v : `https://${v}`;
        cell = `<a href="${escapeHtml(url)}">${escapeHtml(v)}</a>`;
      }
      return `<tr><td style="padding:4px 16px 4px 0;color:#6b6b6b;vertical-align:top">${f.label}</td><td style="padding:4px 0">${cell}</td></tr>`;
    }).join("");

    const html = `<div style="font-family:Georgia,serif;color:#2d2d2d;line-height:1.6">
<table style="border-collapse:collapse;margin-bottom:16px">${rows}</table>
<p style="margin:0 0 4px;color:#6b6b6b">What are you working on?</p>
<p style="margin:0;white-space:pre-wrap">${escapeHtml(data.message)}</p>
<p style="margin-top:24px;color:#999;font-size:13px">Sent from the contact form on sparrowsoft.co. Reply to this email to answer them directly.</p>
</div>`;

    try {
      await env.EMAIL.send({
        to: env.TO,
        from: { email: env.FROM, name: "SparrowSoft website" },
        replyTo: data.email,
        subject,
        text,
        html,
      });
    } catch (err) {
      console.error("send failed", err);
      return reply(502, { ok: false, error: "send" });
    }

    return reply(200, { ok: true });
  },
};

// Turnstile tokens last 5 minutes and work once. If Cloudflare can't be reached,
// treat it as a failed check: the page tells people how to email instead.
async function verifyTurnstile(token, request, env) {
  if (typeof token !== "string" || !token || token.length > 2048) return false;
  try {
    const res = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        secret: env.TURNSTILE_SECRET,
        response: token,
        remoteip: request.headers.get("CF-Connecting-IP") || undefined,
      }),
    });
    const outcome = await res.json();
    if (!outcome.success) console.warn("turnstile rejected", outcome["error-codes"]);
    return outcome.success === true;
  } catch (err) {
    console.error("turnstile check failed", err);
    return false;
  }
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}
