#!/usr/bin/env node
/**
 * Codex plugin MCP server demo: K8s diagnosis incident board.
 *
 * Transport: stdio, newline-delimited JSON-RPC 2.0 (no npm dependencies).
 * UI: one MCP Apps resource bound to the render_incident_board tool.
 */
import { readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PLUGIN_ROOT = path.dirname(fileURLToPath(import.meta.url));
const UI_URI = "ui://codex-diagnosis/incident-board.html";
const UI_FILE = path.join(PLUGIN_ROOT, "ui", "incident-board.html");
const PROTOCOL_VERSION = "2025-06-18";
const SERVER_INFO = { name: "codex-diagnosis", version: "0.1.0" };

const debug = (...parts) => {
  if (process.env.MCP_DEBUG) process.stderr.write(`[codex-diagnosis] ${parts.join(" ")}\n`);
};

const seedIncidents = JSON.parse(
  await readFile(path.join(PLUGIN_ROOT, "data", "incidents.json"), "utf8")
);

const incidents = structuredClone(seedIncidents);

const severityRank = { critical: 0, warning: 1, resolved: 2 };
const openStatuses = new Set(["investigating", "observing"]);

const toSummary = (incident) => ({
  id: incident.id,
  title: incident.title,
  service: incident.service,
  namespace: incident.namespace,
  pod: incident.pod,
  severity: incident.severity,
  status: incident.status,
  startedAt: incident.startedAt,
  duration: incident.duration,
  impact: incident.impact,
  owner: incident.owner,
  signalCount: incident.signals.length,
  checklistTotal: incident.checklist.length,
  checklistDone: incident.checklist.filter((item) => item.done).length
});

const buildStats = (items) => ({
  total: items.length,
  critical: items.filter((item) => item.severity === "critical").length,
  warning: items.filter((item) => item.severity === "warning").length,
  resolved: items.filter((item) => item.severity === "resolved").length,
  open: items.filter((item) => openStatuses.has(item.status)).length,
  openChecks: items.reduce(
    (sum, item) => sum + item.checklist.filter((check) => !check.done).length,
    0
  )
});

const sortIncidents = (items) =>
  [...items].sort((a, b) => {
    const bySeverity = (severityRank[a.severity] ?? 9) - (severityRank[b.severity] ?? 9);
    if (bySeverity !== 0) return bySeverity;
    return String(b.startedAt).localeCompare(String(a.startedAt));
  });

const findIncident = (incidentId) =>
  incidents.find((incident) => incident.id.toLowerCase() === String(incidentId ?? "").toLowerCase());

const textResult = (text, structuredContent) => ({
  content: [{ type: "text", text }],
  structuredContent
});

const SUMMARY_FIELDS = {
  id: { type: "string" },
  title: { type: "string" },
  service: { type: "string" },
  namespace: { type: "string" },
  pod: { type: "string" },
  severity: { type: "string", enum: ["critical", "warning", "resolved"] },
  status: { type: "string" },
  startedAt: { type: "string" },
  duration: { type: "string" },
  impact: { type: "string" },
  owner: { type: "string" },
  signalCount: { type: "integer" },
  checklistTotal: { type: "integer" },
  checklistDone: { type: "integer" }
};

const STATS_SCHEMA = {
  type: "object",
  properties: {
    total: { type: "integer" },
    critical: { type: "integer" },
    warning: { type: "integer" },
    resolved: { type: "integer" },
    open: { type: "integer" },
    openChecks: { type: "integer" }
  },
  required: ["total", "critical", "warning", "resolved", "open", "openChecks"],
  additionalProperties: true
};

const INCIDENT_SUMMARY_SCHEMA = {
  type: "object",
  properties: SUMMARY_FIELDS,
  required: ["id", "title", "severity", "status"],
  additionalProperties: true
};

const INCIDENT_SCHEMA = {
  type: "object",
  properties: {
    ...SUMMARY_FIELDS,
    hypothesis: { type: "string" },
    recommendation: { type: "string" },
    signals: {
      type: "array",
      items: {
        type: "object",
        properties: {
          label: { type: "string" },
          value: { type: "string" },
          state: { type: "string" },
          hint: { type: "string" }
        },
        required: ["label", "value"],
        additionalProperties: true
      }
    },
    checklist: {
      type: "array",
      items: {
        type: "object",
        properties: {
          id: { type: "string" },
          label: { type: "string" },
          done: { type: "boolean" }
        },
        required: ["id", "label", "done"],
        additionalProperties: true
      }
    },
    timeline: {
      type: "array",
      items: {
        type: "object",
        properties: { at: { type: "string" }, text: { type: "string" } },
        required: ["at", "text"],
        additionalProperties: true
      }
    }
  },
  required: ["id", "title", "severity", "status", "checklist"],
  additionalProperties: true
};

const LIST_OUTPUT_SCHEMA = {
  type: "object",
  properties: {
    incidents: { type: "array", items: INCIDENT_SUMMARY_SCHEMA },
    stats: STATS_SCHEMA,
    generatedAt: { type: "string" },
    query: { type: "string" }
  },
  required: ["incidents", "stats"],
  additionalProperties: true
};

const DETAIL_OUTPUT_SCHEMA = {
  type: "object",
  properties: { incident: INCIDENT_SCHEMA, stats: STATS_SCHEMA },
  required: ["incident", "stats"],
  additionalProperties: true
};

const TOGGLE_OUTPUT_SCHEMA = {
  type: "object",
  properties: {
    incident: INCIDENT_SCHEMA,
    change: {
      type: "object",
      properties: {
        incidentId: { type: "string" },
        itemId: { type: "string" },
        done: { type: "boolean" }
      },
      required: ["incidentId", "itemId", "done"],
      additionalProperties: true
    },
    stats: STATS_SCHEMA
  },
  required: ["incident", "change", "stats"],
  additionalProperties: true
};

const RENDER_OUTPUT_SCHEMA = {
  type: "object",
  properties: {
    incidents: { type: "array", items: INCIDENT_SCHEMA },
    focusId: { type: ["string", "null"] },
    stats: STATS_SCHEMA,
    generatedAt: { type: "string" }
  },
  required: ["incidents", "stats"],
  additionalProperties: true
};

const TOOL_DEFINITIONS = [
  {
    name: "list_incidents",
    title: "List diagnosis incidents",
    description:
      "List K8s diagnosis incidents with severity, status and checklist progress. " +
      "Use this first to find incident IDs before calling get_incident or render_incident_board.",
    inputSchema: {
      type: "object",
      properties: {
        severity: {
          type: "string",
          enum: ["critical", "warning", "resolved"],
          description: "Optional severity filter."
        },
        status: {
          type: "string",
          enum: ["investigating", "observing", "mitigated", "resolved"],
          description: "Optional status filter."
        },
        limit: { type: "integer", minimum: 1, maximum: 20, description: "Maximum rows to return." }
      },
      additionalProperties: false
    },
    outputSchema: LIST_OUTPUT_SCHEMA,
    annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false }
  },
  {
    name: "search_incidents",
    title: "Search diagnosis incidents",
    description:
      "Search incidents by free text across title, service, pod, namespace, impact and hypothesis. " +
      "Returns compact matches that can be passed to render_incident_board.",
    inputSchema: {
      type: "object",
      properties: {
        query: { type: "string", description: "Free-text query, for example cpu, OOM, checkout." },
        limit: { type: "integer", minimum: 1, maximum: 20 }
      },
      required: ["query"],
      additionalProperties: false
    },
    outputSchema: LIST_OUTPUT_SCHEMA,
    annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false }
  },
  {
    name: "get_incident",
    title: "Get incident detail",
    description:
      "Get one incident with signals, hypothesis, recommendation, checklist and timeline. " +
      "Use list_incidents first when you do not know the incident ID.",
    inputSchema: {
      type: "object",
      properties: {
        incidentId: { type: "string", description: "Incident ID such as INC-2417." }
      },
      required: ["incidentId"],
      additionalProperties: false
    },
    outputSchema: DETAIL_OUTPUT_SCHEMA,
    annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false }
  },
  {
    name: "toggle_checklist_item",
    title: "Toggle incident checklist item",
    description:
      "Flip one remediation checklist item for an incident. Mutates demo state in memory and " +
      "returns the updated incident so callers can refresh their view.",
    inputSchema: {
      type: "object",
      properties: {
        incidentId: { type: "string" },
        itemId: { type: "string", description: "Checklist item ID such as chk-profiler." },
        done: { type: "boolean", description: "Explicit target state. Omit to flip." }
      },
      required: ["incidentId", "itemId"],
      additionalProperties: false
    },
    outputSchema: TOGGLE_OUTPUT_SCHEMA,
    annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false }
  },
  {
    name: "render_incident_board",
    title: "Render incident board",
    description:
      "Render the interactive incident board UI. Always call list_incidents or search_incidents first, " +
      "then pass the incident IDs or filters you want the user to see. This tool is presentation-only.",
    inputSchema: {
      type: "object",
      properties: {
        incidentIds: {
          type: "array",
          items: { type: "string" },
          description: "Optional subset of incident IDs to display."
        },
        severity: {
          type: "string",
          enum: ["critical", "warning", "resolved"],
          description: "Optional severity filter applied before IDs."
        },
        focusId: { type: "string", description: "Incident to open on the right-hand detail panel." }
      },
      additionalProperties: false
    },
    outputSchema: RENDER_OUTPUT_SCHEMA,
    annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    _meta: {
      ui: { resourceUri: UI_URI, prefersBorder: true },
      "openai/outputTemplate": UI_URI
    }
  }
];

const applyFilters = (args = {}) => {
  let items = [...incidents];
  if (args.severity) items = items.filter((item) => item.severity === args.severity);
  if (args.status) items = items.filter((item) => item.status === args.status);
  if (Array.isArray(args.incidentIds) && args.incidentIds.length > 0) {
    const wanted = new Set(args.incidentIds.map((id) => String(id).toLowerCase()));
    items = items.filter((item) => wanted.has(item.id.toLowerCase()));
  }
  items = sortIncidents(items);
  if (Number.isInteger(args.limit) && args.limit > 0) items = items.slice(0, args.limit);
  return items;
};

const callTool = async (name, args = {}) => {
  if (name === "list_incidents") {
    const items = applyFilters(args);
    const summaries = items.map(toSummary);
    return textResult(
      `${summaries.length} incident(s): ` +
        summaries.map((item) => `${item.id} [${item.severity}] ${item.title}`).join("; "),
      { incidents: summaries, stats: buildStats(items), generatedAt: new Date().toISOString() }
    );
  }

  if (name === "search_incidents") {
    const query = String(args.query ?? "").trim().toLowerCase();
    if (!query) {
      return { isError: true, content: [{ type: "text", text: "query must not be empty." }] };
    }
    const items = incidents.filter((incident) =>
      [incident.id, incident.title, incident.service, incident.pod, incident.namespace, incident.impact, incident.hypothesis]
        .join(" ")
        .toLowerCase()
        .includes(query)
    );
    const limited = sortIncidents(items).slice(0, Number.isInteger(args.limit) ? args.limit : 10);
    return textResult(
      `Found ${limited.length} incident(s) matching "${args.query}".`,
      { query: args.query, incidents: limited.map(toSummary), stats: buildStats(limited) }
    );
  }

  if (name === "get_incident") {
    const incident = findIncident(args.incidentId);
    if (!incident) {
      return {
        isError: true,
        content: [{ type: "text", text: `Incident not found: ${args.incidentId}` }]
      };
    }
    return textResult(
      `${incident.id} ${incident.title} — ${incident.status}, ${incident.severity}. ` +
        `Hypothesis: ${incident.hypothesis}`,
      { incident, stats: buildStats(incidents) }
    );
  }

  if (name === "toggle_checklist_item") {
    const incident = findIncident(args.incidentId);
    if (!incident) {
      return {
        isError: true,
        content: [{ type: "text", text: `Incident not found: ${args.incidentId}` }]
      };
    }
    const item = incident.checklist.find((check) => check.id === args.itemId);
    if (!item) {
      return {
        isError: true,
        content: [{ type: "text", text: `Checklist item not found: ${args.itemId}` }]
      };
    }
    item.done = typeof args.done === "boolean" ? args.done : !item.done;
    return textResult(
      `${incident.id} / ${item.label} is now ${item.done ? "done" : "open"}.`,
      {
        incident,
        change: { incidentId: incident.id, itemId: item.id, done: item.done },
        stats: buildStats(incidents)
      }
    );
  }

  if (name === "render_incident_board") {
    const items = applyFilters(args);
    const focus =
      (args.focusId && items.find((item) => item.id.toLowerCase() === String(args.focusId).toLowerCase())) ||
      items[0] ||
      null;
    return textResult(
      `Rendered incident board with ${items.length} incident(s)` +
        (focus ? `, focusing ${focus.id}.` : "."),
      {
        incidents: items,
        focusId: focus ? focus.id : null,
        stats: buildStats(items),
        generatedAt: new Date().toISOString()
      }
    );
  }

  const error = new Error(`Unknown tool: ${name}`);
  error.code = -32602;
  throw error;
};

const handleRequest = async (message) => {
  const { method, params } = message;

  if (method === "initialize") {
    return {
      protocolVersion: params?.protocolVersion ?? PROTOCOL_VERSION,
      capabilities: {
        tools: { listChanged: false },
        resources: { listChanged: false, subscribe: false }
      },
      serverInfo: SERVER_INFO,
      instructions:
        "K8s diagnosis demo. Call list_incidents first, then render_incident_board to show the interactive board."
    };
  }

  if (method === "ping") return {};

  if (method === "tools/list") return { tools: TOOL_DEFINITIONS };

  if (method === "tools/call") {
    const name = params?.name;
    if (!name) {
      const error = new Error("tools/call requires params.name");
      error.code = -32602;
      throw error;
    }
    return callTool(name, params?.arguments ?? {});
  }

  if (method === "resources/list") {
    return {
      resources: [
        {
          uri: UI_URI,
          name: "incident-board",
          title: "K8s Incident Board",
          description: "Interactive MCP Apps board bound to render_incident_board.",
          mimeType: "text/html;profile=mcp-app",
          _meta: { ui: { prefersBorder: true } }
        }
      ]
    };
  }

  if (method === "resources/read") {
    const uri = params?.uri;
    if (uri !== UI_URI) {
      const error = new Error(`Unknown resource: ${uri}`);
      error.code = -32602;
      throw error;
    }
    const html = await readFile(UI_FILE, "utf8");
    return {
      contents: [
        {
          uri: UI_URI,
          mimeType: "text/html;profile=mcp-app",
          text: html,
          _meta: { ui: { prefersBorder: true, csp: { connectDomains: [], resourceDomains: [] } } }
        }
      ]
    };
  }

  if (method === "prompts/list") return { prompts: [] };

  if (method === "logging/setLevel") return {};

  const error = new Error(`Method not found: ${method}`);
  error.code = -32601;
  throw error;
};

const send = (payload) => {
  process.stdout.write(`${JSON.stringify(payload)}\n`);
};

const handleMessage = async (message) => {
  if (!message || message.jsonrpc !== "2.0") return;

  if (typeof message.method !== "string") return;

  if (message.id === undefined) {
    debug("notification", message.method);
    return;
  }

  try {
    const result = await handleRequest(message);
    send({ jsonrpc: "2.0", id: message.id, result });
  } catch (error) {
    send({
      jsonrpc: "2.0",
      id: message.id,
      error: { code: error.code ?? -32603, message: error.message }
    });
  }
};

let buffer = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  let newlineIndex = buffer.indexOf("\n");
  while (newlineIndex !== -1) {
    const line = buffer.slice(0, newlineIndex).trim();
    buffer = buffer.slice(newlineIndex + 1);
    if (line) {
      try {
        void handleMessage(JSON.parse(line));
      } catch (error) {
        debug("bad json", error.message);
      }
    }
    newlineIndex = buffer.indexOf("\n");
  }
});

process.stdin.on("end", () => process.exit(0));
debug("server started", SERVER_INFO.name, SERVER_INFO.version);

