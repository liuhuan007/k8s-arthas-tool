#!/usr/bin/env node
/**
 * Verify the codex-diagnosis MCP Apps demo without any dependency.
 *
 *   node verify.mjs
 *
 * Checks: manifest wiring, stdio MCP handshake, all five tools, the MCP Apps
 * UI resource (mime type + bridge contract), and structuredContent/outputSchema shape.
 */
import { spawn, spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline";

const ROOT = path.dirname(fileURLToPath(import.meta.url));
const PLUGIN_DIR = path.join(ROOT, "plugins", "codex-diagnosis-app");
const SERVER = path.join(PLUGIN_DIR, "server.mjs");
const UI_URI = "ui://codex-diagnosis/incident-board.html";
const UI_MIME = "text/html;profile=mcp-app";
const TOOL_NAMES = [
  "list_incidents",
  "search_incidents",
  "get_incident",
  "toggle_checklist_item",
  "render_incident_board"
];

const results = [];
const record = (name, ok, detail) => {
  results.push({ name, ok, detail });
  const tag = ok ? "PASS" : "FAIL";
  process.stdout.write(tag.padEnd(5) + " " + name + (detail ? "  — " + detail : "") + "\n");
};

const json = async (file) => JSON.parse(await readFile(file, "utf8"));

/* ---------- tiny JSON Schema subset validator ---------- */

const typeOf = (value) => {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  return typeof value;
};

const matchesType = (type, value) => {
  const actual = typeOf(value);
  if (type === "integer") return actual === "number" && Number.isInteger(value);
  if (type === "number") return actual === "number";
  return actual === type;
};

const validate = (schema, value, at, errors) => {
  if (!schema) return;
  if (schema.type) {
    const allowed = Array.isArray(schema.type) ? schema.type : [schema.type];
    if (!allowed.some((type) => matchesType(type, value))) {
      errors.push(at + ": expected " + allowed.join("|") + ", got " + typeOf(value));
      return;
    }
  }
  if (schema.enum && !schema.enum.includes(value)) {
    errors.push(at + ": " + JSON.stringify(value) + " not in " + JSON.stringify(schema.enum));
  }
  if (schema.type === "object" || (schema.properties && typeOf(value) === "object")) {
    for (const key of schema.required || []) {
      if (!(key in (value || {}))) errors.push(at + "." + key + ": missing required key");
    }
    for (const [key, sub] of Object.entries(schema.properties || {})) {
      if (value && key in value) validate(sub, value[key], at + "." + key, errors);
    }
  }
  if (schema.type === "array" && Array.isArray(value) && schema.items) {
    value.forEach((item, index) => validate(schema.items, item, at + "[" + index + "]", errors));
  }
};

/* ---------- stdio MCP client ---------- */

class Client {
  constructor(child) {
    this.child = child;
    this.nextId = 1;
    this.pending = new Map();
    this.badLines = [];
    this.closed = false;
    createInterface({ input: child.stdout }).on("line", (line) => {
      if (!line.trim()) return;
      let message;
      try {
        message = JSON.parse(line);
      } catch {
        this.badLines.push(line.slice(0, 120));
        return;
      }
      if (message.id !== undefined && this.pending.has(message.id)) {
        const entry = this.pending.get(message.id);
        this.pending.delete(message.id);
        clearTimeout(entry.timer);
        if (message.error) entry.reject(Object.assign(new Error(message.error.message), { code: message.error.code }));
        else entry.resolve(message.result);
      }
    });
    child.on("exit", (code) => {
      this.closed = true;
      for (const entry of this.pending.values()) {
        clearTimeout(entry.timer);
        entry.reject(new Error("server exited with code " + code));
      }
      this.pending.clear();
    });
  }

  request(method, params, timeoutMs = 8000) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error("timeout waiting for " + method));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      this.child.stdin.write(JSON.stringify({ jsonrpc: "2.0", id, method, params: params || {} }) + "\n");
    });
  }

  notify(method, params) {
    this.child.stdin.write(JSON.stringify({ jsonrpc: "2.0", method, params: params || {} }) + "\n");
  }

  close() {
    this.child.stdin.end();
  }
}

const expectError = async (client, method, params, code) => {
  try {
    await client.request(method, params);
    return { ok: false, detail: "expected an error, got a result" };
  } catch (error) {
    return { ok: error.code === code, detail: "code=" + error.code + " message=" + error.message };
  }
};

/* ---------- main ---------- */

const main = async () => {
  const syntax = spawnSync(process.execPath, ["--check", SERVER], { encoding: "utf8" });
  record("server.mjs node --check", syntax.status === 0, syntax.stderr.trim().split("\n")[0] || "ok");

  const plugin = await json(path.join(PLUGIN_DIR, "plugin.json"));
  record("plugin.json name", plugin.name === "codex-diagnosis-app", plugin.name);
  record("plugin.json schema", String(plugin.$schema).includes("agent-plugins.org"), plugin.$schema);

  const mcp = await json(path.join(PLUGIN_DIR, "mcp.json"));
  const server = mcp.mcpServers?.codex_diagnosis;
  record("mcp.json stdio server", Boolean(server) && server.type === "stdio", server ? server.command + " " + (server.args || []).join(" ") : "missing");
  record("mcp.json cwd is PLUGIN_ROOT", server?.cwd === "${PLUGIN_ROOT}", server?.cwd);

  const marketplace = await json(path.join(ROOT, ".agents", "plugins", "marketplace.json"));
  record(
    "marketplace entry",
    marketplace.plugins?.some((entry) => entry.name === plugin.name && entry.source?.path === "./plugins/codex-diagnosis-app"),
    marketplace.name
  );

  const child = spawn(process.execPath, [SERVER], { cwd: PLUGIN_DIR, stdio: ["pipe", "pipe", "pipe"] });
  let stderr = "";
  child.stderr.on("data", (chunk) => { stderr += chunk.toString(); });
  const client = new Client(child);

  try {
    const init = await client.request("initialize", {
      protocolVersion: "2025-06-18",
      capabilities: {},
      clientInfo: { name: "verify.mjs", version: "0.1.0" }
    });
    record("initialize", init.serverInfo?.name === "codex-diagnosis", "protocol " + init.protocolVersion);
    record("capability tools", Boolean(init.capabilities?.tools), JSON.stringify(init.capabilities || {}));
    client.notify("notifications/initialized");

    const list = await client.request("tools/list");
    const tools = list.tools || [];
    record("tools/list count", tools.length === 5, tools.map((tool) => tool.name).join(", "));
    record("tools/list names", TOOL_NAMES.every((name) => tools.some((tool) => tool.name === name)));
    record(
      "tools have inputSchema + outputSchema",
      tools.every((tool) => tool.inputSchema && tool.outputSchema),
      tools.filter((tool) => !tool.outputSchema).map((tool) => tool.name).join(",") || "all 5"
    );

    const renderTool = tools.find((tool) => tool.name === "render_incident_board");
    record(
      "_meta.ui.resourceUri on render tool",
      renderTool?._meta?.ui?.resourceUri === UI_URI,
      renderTool?._meta?.ui?.resourceUri
    );
    record(
      "openai/outputTemplate alias",
      renderTool?._meta?.["openai/outputTemplate"] === UI_URI
    );
    record(
      "only the render tool binds UI",
      tools.filter((tool) => tool._meta?.ui?.resourceUri).length === 1
    );

    const resources = await client.request("resources/list");
    const resource = (resources.resources || []).find((item) => item.uri === UI_URI);
    record("resources/list UI resource", Boolean(resource), resource?.name);
    record("resource mimeType", resource?.mimeType === UI_MIME, resource?.mimeType);

    const read = await client.request("resources/read", { uri: UI_URI });
    const content = (read.contents || [])[0];
    const html = content?.text || "";
    record("resources/read mimeType", content?.mimeType === UI_MIME, content?.mimeType);
    record("resources/read html size", html.length > 15000, html.length + " bytes");
    record(
      "UI implements the MCP Apps bridge",
      html.includes("ui/initialize") &&
        html.includes("ui/notifications/initialized") &&
        html.includes("ui/notifications/tool-result") &&
        html.includes('"tools/call"') &&
        html.includes("ui/message")
    );
    record("UI has preview fallback", html.includes("preview=1") && html.includes("incidents.json"));
    record("UI closes html", html.trimEnd().endsWith("</html>"));

    const callTool = async (name, args) => client.request("tools/call", { name, arguments: args || {} });

    const listed = await callTool("list_incidents", {});
    const listedSchemaErrors = [];
    validate(listOutputSchema(tools), listed.structuredContent, "list_incidents", listedSchemaErrors);
    record("list_incidents structuredContent", (listed.structuredContent?.incidents || []).length === 4, (listed.structuredContent?.incidents || []).map((item) => item.id).join(","));
    record("list_incidents matches outputSchema", listedSchemaErrors.length === 0, listedSchemaErrors[0]);
    record("list_incidents text content", (listed.content || []).some((part) => part.type === "text" && part.text.length > 10));

    const focusId = "INC-2409";
    const detail = await callTool("get_incident", { incidentId: focusId });
    const incident = detail.structuredContent?.incident;
    const detailErrors = [];
    validate(schemaFor(tools, "get_incident"), detail.structuredContent, "get_incident", detailErrors);
    record("get_incident detail", incident?.id === focusId, incident?.title);
    record("get_incident has signals/checklist/timeline",
      Boolean(incident?.signals?.length && incident?.checklist?.length && incident?.timeline?.length));
    record("get_incident matches outputSchema", detailErrors.length === 0, detailErrors[0]);

    const before = incident.checklist.find((item) => item.id === "chk-heap-dump") || incident.checklist[0];
    const toggled = await callTool("toggle_checklist_item", {
      incidentId: focusId,
      itemId: before.id,
      done: !before.done
    });
    const toggleErrors = [];
    validate(schemaFor(tools, "toggle_checklist_item"), toggled.structuredContent, "toggle", toggleErrors);
    record("toggle_checklist_item mutates", toggled.structuredContent?.change?.done === !before.done, before.id);
    record("toggle returns updated incident", Boolean(toggled.structuredContent?.incident?.checklist));
    record("toggle matches outputSchema", toggleErrors.length === 0, toggleErrors[0]);
    await callTool("toggle_checklist_item", { incidentId: focusId, itemId: before.id, done: before.done });

    const searched = await callTool("search_incidents", { query: "cpu" });
    record("search_incidents", (searched.structuredContent?.incidents || []).length >= 1, (searched.structuredContent?.incidents || []).map((item) => item.id).join(","));

    const rendered = await callTool("render_incident_board", { focusId });
    const renderErrors = [];
    validate(schemaFor(tools, "render_incident_board"), rendered.structuredContent, "render", renderErrors);
    record("render_incident_board payload", (rendered.structuredContent?.incidents || []).length >= 1 && rendered.structuredContent.focusId === focusId, rendered.structuredContent?.focusId);
    record("render payload carries full incidents", Boolean(rendered.structuredContent?.incidents?.[0]?.signals));

    const filtered = await callTool("render_incident_board", { severity: "critical" });
    const filteredItems = filtered.structuredContent?.incidents || [];
    record(
      "render severity filter",
      filteredItems.length > 0 && filteredItems.every((item) => item.severity === "critical"),
      filteredItems.map((item) => item.id + ":" + item.severity).join(",")
    );
    record("render matches outputSchema", renderErrors.length === 0, renderErrors[0]);

    const unknownTool = await expectError(client, "tools/call", { name: "nope", arguments: {} }, -32602);
    record("unknown tool returns -32602", unknownTool.ok, unknownTool.detail);
    const unknownMethod = await expectError(client, "does/not/exist", {}, -32601);
    record("unknown method returns -32601", unknownMethod.ok, unknownMethod.detail);

    const ping = await client.request("ping");
    record("ping", typeof ping === "object", JSON.stringify(ping));
    record("stdout stayed pure JSON-RPC", client.badLines.length === 0, client.badLines[0]);
    record("server did not crash", child.exitCode === null && !client.closed);
  } finally {
    client.close();
  }

  const failed = results.filter((item) => !item.ok);
  process.stdout.write("\n" + (results.length - failed.length) + "/" + results.length + " checks passed\n");
  if (stderr.trim()) process.stdout.write("server stderr:\n" + stderr.trim() + "\n");
  if (failed.length) {
    process.stdout.write("failed:\n" + failed.map((item) => " - " + item.name + (item.detail ? ": " + item.detail : "")).join("\n") + "\n");
    process.exitCode = 1;
  }
};

// outputSchema is served by tools/list; keep helper lookups off the hot path.
const schemaFor = (tools, name) => tools.find((tool) => tool.name === name)?.outputSchema;
const listOutputSchema = (tools) => schemaFor(tools, "list_incidents");

main().catch((error) => {
  process.stderr.write("verify failed: " + (error.stack || error.message) + "\n");
  process.exitCode = 1;
});
