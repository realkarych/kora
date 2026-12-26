import { randomBytes } from "node:crypto";
import { isDeepStrictEqual } from "node:util";
import { cwd, exit, hrtime, stdin, stdout } from "node:process";
import { InMemoryCredentialStore } from "@earendil-works/pi-ai";
import { type ServerSentEvent, SseDecoder } from "@earendil-works/pi-ai/utils/sse";
import {
  type AgentSession,
  ModelRuntime,
  type ResourceLoader,
  SessionManager,
  SettingsManager,
  createAgentSession,
  createExtensionRuntime,
  defineTool,
} from "@earendil-works/pi-coding-agent";

const frameLimit = 64 * 1024;
const promptLimit = 32 * 1024;
const responseLimit = 256 * 1024;
const usageLimit = 1024;
const maxToken = 2_147_483_647;
const provider = "anthropic";
const messagesPath = "/v1/messages?beta=true";
const utf8 = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
const exchangeId = /^[0-9a-f]{32}$/;
const callId = /^[a-zA-Z0-9_-]{1,64}$/;
const cutoffText = /^[1-9][0-9]{0,18}$/;
const shellResultLimit = 8 * 1024;
const commandLimit = frameLimit / 2;
const bashDescription = "Run the approved command in the prepared checkout.";
const bashParameters = {
  type: "object",
  properties: { command: { type: "string" } },
  required: ["command"],
  additionalProperties: false,
};

const fileNames = ["read", "edit", "write"] as const;
type FileName = typeof fileNames[number];
type WitnessName = "mcp__kora_pi_witness__probe";
type ToolName = FileName | "bash" | WitnessName;
type Profile = "installed" | "qualification" | "text" | "bash" | "files" | "mcp-witness";
export type WitnessTool = {
  name: WitnessName;
  description: string;
  parameters: {
    type: "object";
    properties: Record<string, never>;
    required: never[];
    additionalProperties: false;
  };
};
type ToolCall = { id: string; name: ToolName; input: Record<string, unknown> };
type ToolResult = { text: string; isError: boolean };
const fileCalls = 3;
const fileDenied = "File tool denied by policy.";
const mcpDenied = "MCP witness tool denied by policy.";
const stringType = { type: "string" };
function parameters(properties: Record<string, unknown>) {
  return { type: "object", properties, required: Object.keys(properties), additionalProperties: false };
}
const replacement = parameters({ oldText: stringType, newText: stringType });
const descriptions = {
  bash: bashDescription,
  read: "Read a checked workspace file.",
  edit: "Replace exact text in a checked workspace file.",
  write: "Write a checked workspace file.",
};
const schemas = {
  bash: bashParameters,
  read: parameters({ path: stringType }),
  edit: parameters({ path: stringType, edits: { type: "array", items: replacement } }),
  write: parameters({ path: stringType, content: stringType }),
};

function installed(profile: Profile | "files-observed" | undefined): boolean {
  return profile === "installed" || profile === "qualification";
}

function initialProfile(count: number, profile: string | undefined, cutoff: string | undefined): Profile | "files-observed" {
  if (count === 4 && profile === undefined && cutoff === undefined) return "text";
  if (count !== 6 || cutoff === undefined || !cutoffText.test(cutoff)) throw new Error();
  if (profile === "bash" || profile === "files" || profile === "files-observed"
    || profile === "mcp-witness" || profile === "installed" || profile === "qualification") return profile;
  throw new Error();
}

function validEndpoint(profile: Profile | "files-observed", origin: string, model: string): boolean {
  const allowed = installed(profile)
    ? origin === "https://api.anthropic.com" && model === "claude-sonnet-5-5"
    : /^http:\/\/127\.0\.0\.1:[1-9][0-9]{0,4}$/.test(origin);
  return allowed && new URL(origin).origin === origin && /^[a-z0-9][a-z0-9-]{0,127}$/.test(model);
}

function namesFor(profile: Profile, witness: WitnessTool | undefined): readonly ToolName[] {
  if (profile === "mcp-witness" && witness) return [witness.name];
  if (installed(profile)) return [...fileNames, "bash"];
  return profile === "files" ? fileNames : profile === "bash" ? ["bash"] : [];
}

function toolShape(name: ToolName, witness: WitnessTool | undefined) {
  if (name === "mcp__kora_pi_witness__probe") {
    if (witness?.name !== name) throw new Error();
    return witness;
  }
  return { name, description: descriptions[name], parameters: schemas[name] };
}

function exactHistory(profile: Profile): boolean {
  return installed(profile) || profile === "files" || profile === "mcp-witness";
}
type PendingCall = {
  id: string;
  challenge: string;
  kind: "bash_result" | "file_result" | "mcp_result";
  resolve: (text: string) => void;
  reject: () => void;
};

type Phase = "init" | "starting" | "credential" | "installing" | "prompt" | "running" | "closed";
type Failure = "protocol" | "startup" | "credential" | "prompt" | "stopped";
type UsageStage = "start" | "delta" | "end";
type UsageFields = Record<string, string | number | boolean | null>;

const tokenFields = [
  ["input_tokens", "input_tokens"],
  ["cache_read_input_tokens", "cached_input_tokens"],
  ["cache_creation_input_tokens", "cache_creation_tokens"],
  ["output_tokens", "output_tokens"],
  ["thinking_tokens", "reasoning_tokens"],
] as const;
type TokenField = typeof tokenFields[number][1];
type Counts = Partial<Record<TokenField, number>>;
const ttlFields = ["ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"] as const;
const nativeCounts = new Set<string>([...tokenFields.map(([native]) => native), ...ttlFields]);
const invalidCount = Symbol();

function frameFields(source: Uint8Array): Record<string, string> {
  const text = utf8.decode(source);
  const parsed: unknown = JSON.parse(text);
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error();
  const values: unknown[] = Object.values(parsed);
  if (values.length > 6 || values.some((value) => typeof value !== "string" || !value.isWellFormed())
    || JSON.stringify(parsed) !== text) throw new Error();
  return parsed as Record<string, string>;
}

function hermeticResources(getAppendSystemPrompt: () => string[]): ResourceLoader {
  const extensions = { extensions: [], errors: [], runtime: createExtensionRuntime() };
  return {
    getExtensions: () => extensions,
    getSkills: () => ({ skills: [], diagnostics: [] }),
    getPrompts: () => ({ prompts: [], diagnostics: [] }),
    getThemes: () => ({ themes: [], diagnostics: [] }),
    getAgentsFiles: () => ({ agentsFiles: [] }),
    getSystemPrompt: () => undefined,
    getSystemPromptSource: () => undefined,
    getAppendSystemPrompt,
    getAppendSystemPromptSources: () => [],
    extendResources: () => { throw new Error(); },
    reload: async () => { throw new Error(); },
  };
}

function requireEmptyToolInventory(session: AgentSession): void {
  if (session.getActiveToolNames().length || session.getCallableToolNames().length
    || session.getAllTools().length || session.agent.state.tools.length) throw new Error();
}

function object(value: unknown): Record<string, unknown> {
  if (value === null || typeof value !== "object" || Array.isArray(value)) throw new Error();
  return value as Record<string, unknown>;
}

function list(value: unknown): unknown[] {
  if (!Array.isArray(value)) throw new Error();
  return value;
}

function strictJson(source: string, checkCounts = false): unknown {
  const value: unknown = JSON.parse(source, checkCounts ? (
    key: string, input: unknown, context?: { source?: string },
  ) => nativeCounts.has(key) && typeof input === "number"
    && !/^(0|[1-9][0-9]{0,9})$/.test(context?.source ?? "") ? invalidCount : input : undefined);
  const objects: Set<string>[] = [];
  for (let index = 0; index < source.length; index++) {
    const token = source[index];
    if (token === '"') {
      const start = index++;
      while (source[index] !== '"') {
        index += source[index] === "\\" ? 2 : 1;
      }
      let after = index + 1;
      while (/[ \n\r\t]/.test(source[after] ?? "")) after++;
      if (source[after] !== ":") continue;
      const key: unknown = JSON.parse(source.slice(start, index + 1));
      const keys = objects.at(-1);
      if (typeof key !== "string" || !keys || keys.has(key)) throw new Error();
      keys.add(key);
    } else if (token === "{") {
      objects.push(new Set());
    } else if (token === "}") {
      objects.pop();
    }
  }
  return value;
}

function commandOf(value: unknown): string {
  const fields = object(value);
  const command = fields.command;
  if (Object.keys(fields).length !== 1 || typeof command !== "string"
    || !command.length || !command.isWellFormed() || command.includes("\0")
    || Buffer.byteLength(command) > commandLimit) throw new Error();
  return command;
}

function checkedString(value: unknown, maximum: number): value is string {
  return typeof value === "string" && value.isWellFormed() && !value.includes("\0")
    && Buffer.byteLength(value) <= maximum;
}

function inputOf(name: ToolName, value: unknown): Record<string, unknown> {
  if (name === "mcp__kora_pi_witness__probe") {
    if (Object.keys(object(value)).length) throw new Error();
    return {};
  }
  if (name === "bash") return { command: commandOf(value) };
  const fields = object(value);
  if (Object.keys(fields).length !== schemas[name].required.length
    || !checkedString(fields.path, 5121) || !fields.path.length) throw new Error();
  if (name === "write" && !checkedString(fields.content, shellResultLimit)) throw new Error();
  if (name === "edit") {
    const edits = list(fields.edits);
    if (!edits.length || edits.length > 16) throw new Error();
    let bytes = 0;
    for (const entry of edits) {
      const { oldText, newText, ...extra } = object(entry);
      if (Object.keys(extra).length || !checkedString(oldText, shellResultLimit) || !oldText.length
        || !checkedString(newText, shellResultLimit)) throw new Error();
      bytes += Buffer.byteLength(oldText) + Buffer.byteLength(newText);
    }
    if (bytes > shellResultLimit) throw new Error();
  }
  return fields;
}

function resultOf(source: string, denied: string): ToolResult {
  const { text, isError, ...extra } = object(strictJson(source));
  if (Object.keys(extra).length || typeof text !== "string" || !text.isWellFormed()
    || Buffer.byteLength(text) > shellResultLimit || typeof isError !== "boolean"
    || (isError && text !== denied)) throw new Error();
  return { text, isError };
}

function usageObject(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : undefined;
}

function tokenCount(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 && value <= maxToken;
}

class UsageWitness {
  readonly counts: Counts = {};
  private observedAt: string | null = null;
  private ttl: readonly [number, number] | undefined;
  private readonly preceding: Counts;
  private readonly emit: (fields: UsageFields) => Promise<void>;

  constructor(
    preceding: Counts,
    emit: (fields: UsageFields) => Promise<void>,
  ) {
    this.preceding = preceding;
    this.emit = emit;
  }

  async progress(): Promise<void> {
    await this.emit({ stage: "progress" });
  }

  async record(stage: UsageStage, native?: unknown): Promise<void> {
    const fields = usageObject(native);
    const details = fields?.output_tokens_details;
    const outputDetails = usageObject(details);
    let gap = (native != null && !fields) || (details != null && !outputDetails);
    let unusableCacheTotal = false;
    const accepted: Counts = {};
    for (const [name, target] of tokenFields) {
      const value = target === "reasoning_tokens" ? outputDetails?.[name] : fields?.[name];
      if (value == null) continue;
      if (!tokenCount(value) || value < (this.counts[target] ?? 0)
        || value + (this.preceding[target] ?? 0) > maxToken
        || (target === "reasoning_tokens" && value > (this.counts.output_tokens ?? 0))) {
        gap = true;
        unusableCacheTotal ||= target === "cache_creation_tokens";
        continue;
      }
      accepted[target] = this.counts[target] = value;
    }
    const ttl = unusableCacheTotal ? undefined : this.readTtl(fields?.cache_creation);
    if (this.ttl && this.ttl[0] + this.ttl[1] !== this.counts.cache_creation_tokens) this.ttl = undefined;
    gap ||= ttl === false;
    if (Object.keys(accepted).length || ttl) this.observedAt = new Date().toISOString();
    await this.emit({
      stage, gap, observed_at: this.observedAt, ...accepted,
      ...(ttl ? { cache_5m: ttl[0], cache_1h: ttl[1] } : {}),
    });
  }

  private readTtl(native: unknown): readonly [number, number] | false | undefined {
    if (native == null) return undefined;
    const fields = usageObject(native);
    if (!fields) return false;
    const short = fields[ttlFields[0]];
    const long = fields[ttlFields[1]];
    if ((short != null && !tokenCount(short)) || (long != null && !tokenCount(long))) return false;
    if (short == null || long == null) return undefined;
    if (short + long !== this.counts.cache_creation_tokens
      || (this.ttl && (short < this.ttl[0] || long < this.ttl[1]))) return false;
    return this.ttl = [short, long];
  }
}

class MessageWitness {
  private readonly decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  private readonly events = new SseDecoder();
  private state: "start" | "blocks" | "stop" | "ended" = "start";
  private nextIndex = 0;
  private open: {
    type: string;
    input?: { id: string; name: ToolName; parts: string[]; bytes: number };
    parts?: string[];
    signature?: string[];
  } | undefined;
  private call: ToolCall | undefined;
  private hasTextBlock = false;
  private hasNonemptyText = false;
  readonly blocks: Record<string, unknown>[] = [];
  readonly texts: string[] = [];

  constructor(
    model: string, profile: Profile, names: readonly ToolName[], usage: UsageWitness | undefined,
  ) {
    this.model = model;
    this.profile = profile;
    this.names = names;
    this.usage = usage;
  }

  private readonly model: string;
  private readonly profile: Profile;
  private readonly names: readonly ToolName[];
  private readonly usage: UsageWitness | undefined;
  messageId: string | undefined;

  async push(chunk: Uint8Array): Promise<void> {
    this.decoder.decode(chunk, { stream: true });
    for (const event of this.events.push(chunk)) await this.accept(event);
  }

  async finish(): Promise<ToolCall | undefined> {
    this.decoder.decode();
    if (this.events.end().length || this.state !== "ended") throw new Error();
    await this.usage?.record("end");
    return this.call;
  }

  get hasExplicitEmptyText(): boolean {
    return this.hasTextBlock && !this.hasNonemptyText;
  }

  private async accept(event: ServerSentEvent): Promise<void> {
    const countFields = this.usage !== undefined && (event.event === "message_start" || event.event === "message_delta");
    const data = object(strictJson(event.data, countFields));
    if (event.event !== data.type || this.state === "ended") throw new Error();
    if (data.type === "ping") return;
    if (this.state === "start" && data.type === "message_start") {
      const message = object(data.message);
      if (message.model !== this.model || message.role !== "assistant" || message.type !== "message"
        || list(message.content).length || message.stop_reason !== null) throw new Error();
      if (typeof message.id === "string") this.messageId = message.id;
      this.state = "blocks";
      await this.usage?.record("start", message.usage);
    } else if (this.state === "blocks" && data.type === "content_block_start") {
      if (this.open || data.index !== this.nextIndex) throw new Error();
      const block = object(data.content_block);
      if (block.type === "tool_use") {
        const name = this.names.find((name) => name === block.name);
        if (!name || this.call || typeof block.id !== "string"
          || !callId.test(block.id) || Object.keys(object(block.input)).length) throw new Error();
        this.open = { type: block.type, input: { id: block.id, name, parts: [], bytes: 0 } };
      } else {
        const text = block.type === "text" && typeof block.text === "string";
        const thinking = block.type === "thinking" && typeof block.thinking === "string"
          && (!Object.hasOwn(block, "signature") || typeof block.signature === "string");
        if ((!text && !thinking) || typeof block.type !== "string") throw new Error();
        if (text) this.hasNonemptyText ||= block.text !== "";
        this.open = { type: block.type };
        if (exactHistory(this.profile)) {
          this.open.parts = [String(text ? block.text : block.thinking)];
          this.open.signature = [String(block.signature ?? "")];
        }
      }
    } else if (this.state === "blocks" && data.type === "content_block_delta") {
      if (!this.open || data.index !== this.nextIndex) throw new Error();
      this.delta(object(data.delta), this.open);
      if (installed(this.profile)) await this.usage?.progress();
    } else if (this.state === "blocks" && data.type === "content_block_stop") {
      if (!this.open || data.index !== this.nextIndex) throw new Error();
      if (this.open.input) {
        const { id, name, parts } = this.open.input;
        this.call = { id, name, input: inputOf(name, strictJson(parts.join(""))) };
        if (exactHistory(this.profile)) this.blocks.push({ type: "tool_use", ...this.call });
      } else if (this.open.parts) {
        const text = this.open.parts.join("");
        const signature = this.open.signature?.join("") ?? "";
        if (!text.isWellFormed() || !signature.isWellFormed()) throw new Error();
        if (this.open.type === "text") this.texts.push(text);
        if (this.open.type === "thinking" && signature.trim()) {
          this.blocks.push({ type: "thinking", thinking: text, signature });
        } else if (text.trim()) {
          this.blocks.push({ type: "text", text });
        }
      }
      this.hasTextBlock ||= this.open.type === "text";
      this.open = undefined;
      this.nextIndex++;
    } else if (this.state === "blocks" && data.type === "message_delta") {
      if (this.open || !this.nextIndex
        || ((this.profile === "bash" || this.profile === "mcp-witness") && this.names.length !== Number(!!this.call))
        || object(data.delta).stop_reason !== (this.call ? "tool_use" : "end_turn")
        || Object.hasOwn(data, "input_transformations")) throw new Error();
      this.state = "stop";
      await this.usage?.record("delta", data.usage);
    } else if (this.state === "stop" && data.type === "message_stop") {
      this.state = "ended";
    } else {
      throw new Error();
    }
  }

  private delta(delta: Record<string, unknown>, open: NonNullable<MessageWitness["open"]>): void {
    if (open.input) {
      if (delta.type !== "input_json_delta" || typeof delta.partial_json !== "string"
        || !delta.partial_json.length) throw new Error();
      open.input.bytes += Buffer.byteLength(delta.partial_json);
      if (open.input.bytes > commandLimit) throw new Error();
      open.input.parts.push(delta.partial_json);
    } else if (open.type === "text" && delta.type === "text_delta" && typeof delta.text === "string") {
      this.hasNonemptyText ||= delta.text.length !== 0;
      open.parts?.push(delta.text);
    } else if (open.type === "thinking" && delta.type === "thinking_delta" && typeof delta.thinking === "string") {
      open.parts?.push(delta.thinking);
    } else if (open.type === "thinking" && delta.type === "signature_delta" && typeof delta.signature === "string") {
      open.signature?.push(delta.signature);
    } else {
      throw new Error();
    }
  }
}

async function boundedBody(request: Request, signal: AbortSignal): Promise<ArrayBuffer> {
  const reader = request.body?.getReader();
  if (!reader) throw new Error();
  const bytes = new Uint8Array(responseLimit);
  const cancel = () => { void reader.cancel().catch(() => undefined); };
  signal.addEventListener("abort", cancel, { once: true });
  let size = 0;
  try {
    for (;;) {
      signal.throwIfAborted();
      const next = await reader.read();
      signal.throwIfAborted();
      if (next.done) return bytes.buffer.slice(0, size);
      if (next.value.byteLength > bytes.length - size) throw new Error();
      bytes.set(next.value, size);
      size += next.value.byteLength;
    }
  } finally {
    signal.removeEventListener("abort", cancel);
    cancel();
    reader.releaseLock();
  }
}

function requireCredentialFree(root: unknown, key: string): void {
  const pending = [root];
  while (pending.length) {
    const value = pending.pop();
    if (typeof value === "string" && value.includes(key)) throw new Error();
    if (value !== null && typeof value === "object") {
      for (const [name, member] of Object.entries(value)) {
        if (name.includes(key)) throw new Error();
        pending.push(member);
      }
    }
  }
}

class ModelExchange {
  private used = 0;
  private remaining = responseLimit;
  private history: unknown[] | undefined;
  private preceding: Counts = {};
  private readonly seen = new Set<string>();
  private assistant: unknown[] = [];
  call: ToolCall | undefined;
  turnId: string | undefined;
  result: ToolResult | undefined;
  terminal = false;
  errorStatus: number | undefined;
  terminalHasExplicitEmptyText = false;
  terminalText: string | undefined;
  prompt: string | undefined;

  relay: ((body: string) => Promise<Response>) | undefined;
  private readonly destination: string;
  private readonly model: string;
  private readonly profile: Profile;
  private readonly signal: AbortSignal;
  private readonly cutoff: bigint | undefined;
  private readonly credential: () => string | undefined;
  private readonly usage: (fields: UsageFields) => Promise<void>;
  private readonly witness: WitnessTool | undefined;

  constructor(
    destination: string,
    model: string,
    profile: Profile,
    signal: AbortSignal,
    cutoff: bigint | undefined,
    credential: () => string | undefined,
    usage: (fields: UsageFields) => Promise<void>,
    witness: WitnessTool | undefined,
  ) {
    this.destination = destination;
    this.model = model;
    this.profile = profile;
    this.signal = signal;
    this.cutoff = cutoff;
    this.credential = credential;
    this.usage = usage;
    this.witness = witness;
  }

  private requireCurrent(signal: AbortSignal): void {
    signal.throwIfAborted();
    if (this.cutoff !== undefined && hrtime.bigint() >= this.cutoff) throw new Error();
  }

  readonly fetch: typeof fetch = async (input, init) => {
    this.signal.throwIfAborted();
    const request = new Request(input, init);
    const first = this.used === 0;
    if (request.url !== this.destination || request.method !== "POST"
      || (!first && (!this.call || !this.result || this.terminal))) throw new Error();
    this.used++;
    const signal = AbortSignal.any([request.signal, this.signal]);
    const bytes = await boundedBody(request, signal);
    const source = utf8.decode(bytes);
    const key = this.credential();
    if (!key || source.includes(key)) throw new Error();
    const body = object(strictJson(source));
    requireCredentialFree(body, key);
    this.requireRequest(body, first);
    this.call = this.result = undefined;
    this.requireCurrent(signal);
    if (installed(this.profile) && (request.headers.get("x-api-key") !== key || request.headers.has("authorization"))) throw new Error();
    const response = this.profile === "qualification" ? await this.relay?.(source) : await fetch(request.url, {
      method: request.method,
      headers: request.headers,
      body: bytes,
      redirect: "error",
      signal,
    });
    if (!response?.ok || !response.body) {
      if (response && installed(this.profile) && response.status >= 400) {
        this.errorStatus = response.status;
        void response.body?.cancel().catch(() => undefined);
      }
      throw new Error();
    }
    const responseNumber = this.used;
    const usage = exactHistory(this.profile) && !installed(this.profile) ? undefined : new UsageWitness(this.preceding, (fields) => {
      this.requireCurrent(signal);
      return this.usage({ ...fields, model: this.model, response: responseNumber });
    });
    const names = first || installed(this.profile) && responseNumber <= 5 || this.profile === "files" && responseNumber <= fileCalls
      ? namesFor(this.profile, this.witness) : [];
    const witness = new MessageWitness(this.model, this.profile, names, usage);
    const stream = response.body.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
      transform: async (chunk, output) => {
        this.remaining -= chunk.byteLength;
        if (this.remaining < 0) throw new Error();
        await witness.push(chunk);
        output.enqueue(chunk);
      },
      flush: async () => {
        const call = await witness.finish();
        if (usage) {
          for (const [, name] of tokenFields) {
            this.preceding[name] = (this.preceding[name] ?? 0) + (usage.counts[name] ?? 0);
          }
        }
        if (call) {
          if (this.seen.has(call.id)) throw new Error();
          this.seen.add(call.id);
          this.call = call;
          this.turnId = witness.messageId;
          this.assistant = witness.blocks;
        } else {
          this.terminal = true;
          this.terminalHasExplicitEmptyText = witness.hasExplicitEmptyText;
          if (exactHistory(this.profile)) this.terminalText = witness.texts.join("");
        }
      },
    }));
    return new Response(stream, {
      status: response.status,
      statusText: response.statusText,
      headers: response.headers,
    });
  };

  private requireRequest(body: Record<string, unknown>, first: boolean): void {
    const tools = list(body.tools ?? []);
    const names = namesFor(this.profile, this.witness);
    if (body.model !== this.model || body.stream !== true || Object.hasOwn(body, "fallbacks")
      || tools.length !== names.length) throw new Error();
    for (const [index, name] of names.entries()) {
      const tool = object(tools[index]);
      const definition = toolShape(name, this.witness);
      if (tool.name !== name || tool.description !== definition.description
        || !isDeepStrictEqual(tool.input_schema, definition.parameters)
        || (Object.hasOwn(tool, "eager_input_streaming") && tool.eager_input_streaming !== true)
        || Object.keys(tool).some((key) => !["name", "description", "input_schema", "eager_input_streaming"].includes(key))) throw new Error();
    }
    const history = list(body.messages);
    if (first) {
      if (history.length !== 1 || object(history[0]).role !== "user"
        || (exactHistory(this.profile) && !isDeepStrictEqual(history[0], {
          role: "user", content: [{ type: "text", text: this.prompt }],
        }))) throw new Error();
      this.history = history;
      return;
    }
    const preceding = this.history?.length ?? 0;
    if (!preceding || history.length !== preceding + 2
      || !isDeepStrictEqual(history.slice(0, preceding), this.history)) throw new Error();
    const assistant = object(history[preceding]);
    const user = object(history[preceding + 1]);
    if (assistant.role !== "assistant" || user.role !== "user") throw new Error();
    const blocks = list(assistant.content).map(object);
    const toolsUsed = blocks.filter((block) => block.type === "tool_use");
    if (toolsUsed.length !== 1 || blocks.some((block) => !["tool_use", "text", "thinking"].includes(String(block.type)))
      || !isDeepStrictEqual(toolsUsed[0], { type: "tool_use", ...this.call })
      || (exactHistory(this.profile) && !isDeepStrictEqual(blocks, this.assistant))
      || !isDeepStrictEqual(user.content, [{
        type: "tool_result", tool_use_id: this.call?.id, content: this.result?.text, is_error: this.result?.isError,
      }])) throw new Error();
    this.history = history;
  }
}

class Bridge {
  private phase: Phase = "init";
  private readonly buffer = Buffer.alloc(frameLimit - 1);
  private readonly stop = new AbortController();
  private end = 0;
  private pendingWrite: Promise<void> | undefined;
  private nonce: string | undefined;
  private staged: (() => void) | undefined;
  private readonly challenges: string[] = [];
  private session: AgentSession | undefined;
  private profile: Profile | undefined;
  private systemPromptAppend: string[] = [];
  private models: ModelRuntime | undefined;
  private model: string | undefined;
  private key: string | undefined;
  private exchange: ModelExchange | undefined;
  private pendingCall: PendingCall | undefined;
  private pendingModel: ((value: Response) => void) | undefined;
  private rebuild: (() => void) | undefined;
  private observeTurns = false;
  private readonly witness: WitnessTool | undefined;

  constructor(witness: WitnessTool | undefined) {
    this.witness = witness;
  }

  run(): void {
    process.on("uncaughtException", () => exit(1));
    process.on("unhandledRejection", () => exit(1));
    stdin.on("data", (chunk: Buffer) => this.receive(chunk));
    stdin.on("end", () => this.fail("stopped"));
    stdin.on("error", () => this.fail("protocol"));
    stdout.on("error", () => exit(1));
  }

  private receive(chunk: Buffer): void {
    try {
      let offset = 0;
      while (offset < chunk.byteLength) {
        const lf = chunk.indexOf(10, offset);
        const end = lf === -1 ? chunk.byteLength : lf;
        const count = end - offset;
        if (this.end + count >= frameLimit) throw new Error();
        chunk.copy(this.buffer, this.end, offset, end);
        this.end += count;
        if (lf === -1) return;

        const frame = this.buffer.subarray(0, this.end);
        try {
          const fields = frameFields(frame);
          if (fields.kind === "activate" && lf + 1 !== chunk.byteLength) throw new Error();
          this.accept(fields);
        } finally {
          frame.fill(0);
          this.end = 0;
        }
        offset = lf + 1;
      }
    } catch {
      this.fail("protocol");
    }
  }

  private accept(fields: Record<string, string>): void {
    const {
      kind, nonce, challenge, origin, model, key, text, id, call, result, profile, cutoff,
      system_prompt_append: systemPromptAppend,
    } = fields;
    const count = Object.keys(fields).length;
    if (!nonce || !exchangeId.test(nonce) || (this.nonce !== undefined && nonce !== this.nonce)) throw new Error();
    if (this.pendingModel && this.profile === "qualification" && this.phase === "running"
      && kind === "model_result" && count === 4 && challenge === this.challenges.at(-1) && result !== undefined) {
      const reply = this.pendingModel;
      this.pendingModel = undefined;
      if (!/^(200|[45][0-9]{2})\n/.test(result)) throw new Error();
      reply(new Response(result.slice(4), {
        status: Number(result.slice(0, 3)), headers: { "content-type": "text/event-stream" },
      }));
      return;
    }
    if (!this.staged && this.phase === "running" && count === 6
      && this.pendingCall && kind === this.pendingCall.kind
      && call === this.pendingCall.challenge && id === this.pendingCall.id
      && challenge === this.challenges.at(-1) && result !== undefined
      && (kind === "file_result" || installed(this.profile) || Buffer.byteLength(result) <= shellResultLimit)) {
      const pending = this.pendingCall;
      this.stage("running", async () => pending.resolve(result), "prompt");
      return;
    }
    if (kind === "activate") {
      const activate = this.staged;
      if (!activate || count !== 3 || !challenge || !exchangeId.test(challenge)
        || challenge === nonce || challenge === this.pendingCall?.challenge
        || this.challenges.includes(challenge)) throw new Error();
      this.staged = undefined;
      this.challenges.push(challenge);
      activate();
      return;
    }

    if (this.staged) throw new Error();
    if (this.phase === "init" && kind === "init") {
      const selected = initialProfile(count, profile, cutoff);
      if (!origin || !model || !validEndpoint(selected, origin, model)) throw new Error();
      this.nonce = nonce;
      this.observeTurns = selected === "files-observed";
      const deadline = cutoff === undefined ? undefined : BigInt(cutoff);
      if (deadline !== undefined && deadline > (1n << 63n) - 1n) throw new Error();
      this.stage("starting", () => this.start(origin, model, selected === "files-observed" ? "files" : selected, deadline), "startup");
    } else if (this.phase === "credential" && kind === "credential" && count === 3 && key !== undefined) {
      this.stage("installing", () => this.installCredential(key), "credential");
    } else if (this.phase === "prompt" && kind === "prompt" && text !== undefined
      && (count === 3 && systemPromptAppend === undefined
        || count === 4 && systemPromptAppend !== undefined && (this.profile === "text" || installed(this.profile)))) {
      this.stage("running", () => this.prompt(text, systemPromptAppend), "prompt");
    } else {
      throw new Error();
    }
  }

  private stage(phase: Phase, action: () => Promise<void>, code: Failure): void {
    this.staged = () => {
      this.phase = phase;
      void action().catch(() => this.fail(code));
    };
  }

  private async start(origin: string, modelId: string, profile: Profile, cutoff: bigint | undefined): Promise<void> {
    if ((profile === "mcp-witness") !== (this.witness !== undefined)) throw new Error();
    const models = await ModelRuntime.create({
      credentials: new InMemoryCredentialStore(),
      modelsPath: null,
      allowModelNetwork: false,
      refreshOnCreate: false,
      signal: this.stop.signal,
    });
    const model = models.getPhysicalModel(provider, modelId);
    if (model?.api !== "anthropic-messages" || model.provider !== provider || model.id !== modelId
      || (installed(profile) && model.baseUrl !== origin)) throw new Error();

    const workspace = cwd();
    const names = [...namesFor(profile, this.witness)];
    const definitions = names.map((name) => {
      const definition = toolShape(name, this.witness);
      const execute = async (id: string, args: unknown, signal?: AbortSignal) => {
        const result = await this.tool(id, name, inputOf(name, args), signal);
        return { content: [{ type: "text" as const, text: result.text }], details: undefined, isError: result.isError };
      };
      return { execute, tool: defineTool<typeof definition.parameters, undefined>({
        ...definition, label: name === "bash" ? "Bash" : name,
        constrainedSampling: false, execute,
      }) };
    });
    const { session } = await createAgentSession({
      cwd: workspace,
      agentDir: workspace,
      modelRuntime: models,
      model: { ...model, baseUrl: origin, compat: installed(profile) ? {
        ...model.compat, supportsMidConvoToolChanges: false, supportsMidConvoEffort: false, supportsMessageThreads: false,
      } : model.compat },
      thinkingLevel: "off",
      noTools: "all",
      tools: names,
      customTools: definitions.map(({ tool }) => tool),
      resourceLoader: hermeticResources(() => this.systemPromptAppend),
      sessionManager: SessionManager.inMemory(workspace),
      settingsManager: SettingsManager.inMemory({
        compaction: { enabled: false },
        retry: { enabled: false, provider: { maxRetries: 0 } },
        cacheWarming: "off",
      }, { projectTrusted: false }),
    });
    this.session = session;
    this.stop.signal.throwIfAborted();
    const verify = () => {
      const all = session.getAllTools();
      const active = session.agent.state.tools;
      if (!isDeepStrictEqual(session.getActiveToolNames(), names)
        || !isDeepStrictEqual(session.getCallableToolNames(), installed(profile) ? ["read", "bash", "edit", "write"] : names)
        || !isDeepStrictEqual(all.map(({ name }) => name).sort(), [...names].sort())
        || !isDeepStrictEqual(active.map(({ name }) => name), names)) throw new Error();
      for (const [index, { tool, execute }] of definitions.entries()) {
        const registered = all.find(({ name }) => name === tool.name);
        const wrapper = active[index];
        if (!registered || !wrapper || session.getToolDefinition(tool.name) !== tool || tool.execute !== execute
          || registered.parameters !== tool.parameters || registered.sourceInfo?.source !== "sdk"
          || registered.sourceInfo.path !== `<sdk:${tool.name}>` || registered.exposure !== "direct"
          || wrapper.parameters !== tool.parameters || typeof wrapper.execute !== "function"
          || wrapper.execute === execute) throw new Error();
      }
      return active;
    };
    const active = verify();
    this.rebuild = () => {
      session.setActiveToolsByName(names);
      wrappers = verify().map((tool) => tool.execute);
    };
    let wrappers = active.map((tool) => tool.execute);
    const stream = session.agent.streamFunction;
    const exchange = new ModelExchange(
      origin + messagesPath, modelId, profile, this.stop.signal, cutoff, () => this.key,
      (fields) => this.send({ kind: "usage", ...fields }), this.witness,
    );
    if (profile === "qualification") exchange.relay = async (body) => {
      if (this.pendingModel) throw new Error();
      const waiting = new Promise<Response>((resolve) => { this.pendingModel = resolve; });
      await this.send({ kind: "model", body });
      return waiting;
    };
    this.exchange = exchange;
    session.agent.streamFunction = (selected, context, options) => {
      const current = session.agent.state.tools;
      if (this.phase !== "running" || selected.id !== modelId || selected.provider !== provider
        || selected.api !== "anthropic-messages" || selected.baseUrl !== origin
        || (exactHistory(profile) && (current.length !== names.length
          || current.some(({ name, execute }, index) => name !== names[index] || execute !== wrappers[index])))) throw new Error();
      return stream(selected, context, {
        ...options,
        fetch: exchange.fetch,
        cacheRetention: "none",
        maxRetries: 0,
        env: {},
      });
    };
    this.models = models;
    this.model = modelId;
    this.profile = profile;
    this.phase = "credential";
    this.send({ kind: "ready" });
  }

  private async installCredential(key: string): Promise<void> {
    await this.pendingWrite;
    this.stop.signal.throwIfAborted();
    if (!this.models || !key || !/^[!-~]{1,4096}$/.test(key) || key.includes("sk-ant-oat")) throw new Error();
    await this.models.setRuntimeApiKey(provider, key, { signal: this.stop.signal });
    this.stop.signal.throwIfAborted();
    this.key = key;
    this.phase = "prompt";
    this.send({ kind: "credential_ready" });
  }

  private async tool(id: string, name: ToolName, input: Record<string, unknown>, signal?: AbortSignal): Promise<ToolResult> {
    signal?.throwIfAborted();
    this.stop.signal.throwIfAborted();
    const exchange = this.exchange;
    if (this.phase !== "running" || this.pendingCall || !exchange || exchange.result
      || !isDeepStrictEqual(exchange.call, { id, name, input }) || !this.key) throw new Error();
    requireCredentialFree(input, this.key);
    const turn = exchange.turnId;
    if (this.observeTurns && (!turn || !callId.test(turn) || turn.includes(this.key) || id.includes(this.key))) throw new Error();
    const challenge = randomBytes(16).toString("hex");
    if (this.challenges.includes(challenge) || challenge === this.nonce) throw new Error();
    const bash = name === "bash";
    const mcp = name === this.witness?.name;
    const reply = new Promise<string>((resolve, reject) => {
      this.pendingCall = {
        id, challenge, kind: bash ? "bash_result" : mcp ? "mcp_result" : "file_result",
        resolve, reject: () => reject(new Error()),
      };
    });
    const stopped = () => this.fail("stopped");
    signal?.addEventListener("abort", stopped, { once: true });
    this.send(bash
      ? { kind: "bash_call", id, call: challenge, command: commandOf(input) }
      : {
        kind: mcp ? "mcp_call" : "file_call", id, call: challenge, name, action: JSON.stringify(input),
        ...(this.observeTurns ? { turn } : {}),
      });
    try {
      const value = await reply;
      signal?.throwIfAborted();
      this.stop.signal.throwIfAborted();
      const result = bash && !installed(this.profile) ? { text: value, isError: false }
        : resultOf(value, bash ? "Shell tool denied by policy." : mcp ? mcpDenied : fileDenied);
      if (result.text.includes(this.key)) throw new Error();
      exchange.result = result;
      return result;
    } finally {
      signal?.removeEventListener("abort", stopped);
      this.pendingCall = undefined;
    }
  }

  private async prompt(text: string, systemPromptAppend: string | undefined): Promise<void> {
    await this.pendingWrite;
    this.stop.signal.throwIfAborted();
    const session = this.session;
    if (!session || !this.exchange || !text.length || Buffer.byteLength(text) > promptLimit
      || !this.key || text.includes(this.key) || systemPromptAppend?.includes(this.key)) throw new Error();

    if (systemPromptAppend !== undefined) {
      if (!this.rebuild) throw new Error();
      if (!installed(this.profile)) requireEmptyToolInventory(session);
      this.systemPromptAppend = [systemPromptAppend];
      this.rebuild();
      if (!installed(this.profile)) requireEmptyToolInventory(session);
    }
    this.exchange.prompt = text;
    await session.prompt(text, { expandPromptTemplates: false });
    if (this.phase !== "running") return;
    const message = session.messages.at(-1);
    if (!this.exchange?.terminal || message?.role !== "assistant" || message.stopReason !== "stop"
      || message.rawStopReason !== "end_turn" || message.provider !== provider
      || message.model !== this.model
      || (Object.hasOwn(message, "responseModel") && message.responseModel !== this.model)) throw new Error();
    const segments = message.content.flatMap((part) => part.type === "text" ? [part.text] : []);
    if (segments.some((segment) => typeof segment !== "string" || !segment.isWellFormed())) throw new Error();
    const answer = segments.join("");
    const confirmedEmpty = segments.length > 0 && this.exchange.terminalHasExplicitEmptyText;
    if ((!answer.length && !confirmedEmpty) || answer.includes(this.key)
      || (this.exchange.terminalText !== undefined && answer !== this.exchange.terminalText)) throw new Error();
    session.dispose();
    this.phase = "closed";
    this.send({ kind: "terminal", text: answer }, 0);
  }

  private fail(code: Failure): void {
    if (this.phase === "closed") return;
    this.phase = "closed";
    this.stop.abort();
    this.buffer.fill(0);
    this.key = undefined;
    this.staged = undefined;
    this.pendingCall?.reject();
    try {
      this.session?.dispose();
    } catch {
      exit(1);
    }
    if (this.pendingWrite || !this.challenges.length) exit(1);
    const status = this.exchange?.errorStatus;
    this.send({ kind: "failure", code, ...(code === "prompt" && status ? { status } : {}) }, 1);
  }

  private send(value: UsageFields, exitCode?: number): Promise<void> {
    const frame = JSON.stringify({ ...value, nonce: this.nonce, challenge: this.challenges.at(-1) }) + "\n";
    if (this.pendingWrite || Buffer.byteLength(frame) > (value.kind === "usage" ? usageLimit : frameLimit)) exit(1);
    this.pendingWrite = new Promise((written) => {
      stdout.write(frame, "utf8", (error) => {
        this.pendingWrite = undefined;
        if (error) exit(1);
        if (exitCode !== undefined) exit(exitCode);
        written();
      });
    });
    return this.pendingWrite;
  }
}

export function startBridge(witness?: WitnessTool): void {
  new Bridge(witness).run();
}
