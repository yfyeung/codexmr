// ModelRouter does not need repository remote URLs in Codex's telemetry.
// Keep turn/session IDs and the rest of the protocol metadata unchanged.
function record(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function onProvider(body, ctx) {
  if (ctx.protocol !== "responses" || !ctx.provider || ctx.provider.id !== "codex-upstream") return;
  if (!record(body) || !record(body.client_metadata)) return;
  const metadata = body.client_metadata;
  let changed = false;
  for (const key of Object.keys(metadata)) {
    if (key.toLowerCase() !== "x-codex-turn-metadata") continue;
    const raw = metadata[key];
    let turn;
    try {
      turn = typeof raw === "string" ? JSON.parse(raw) : raw;
    } catch (_) {
      // Unparseable optional telemetry must not carry an unchecked URL.
      delete metadata[key];
      changed = true;
      continue;
    }
    if (!record(turn)) {
      delete metadata[key];
      changed = true;
      continue;
    }
    if (!record(turn.workspaces)) continue;
    let removed = false;
    for (const path of Object.keys(turn.workspaces)) {
      const workspace = turn.workspaces[path];
      if (record(workspace) && Object.prototype.hasOwnProperty.call(workspace, "associated_remote_urls")) {
        delete workspace.associated_remote_urls;
        removed = true;
      }
    }
    if (removed) {
      metadata[key] = typeof raw === "string" ? JSON.stringify(turn) : turn;
      changed = true;
    }
  }
  if (changed) return body;
}
