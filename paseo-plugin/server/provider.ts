import { createHash } from "node:crypto";
import { readFileSync, statSync } from "node:fs";
import path from "node:path";

// Pure launch logic. Only node built-ins are imported at runtime so tests run without the SDK.

export const PROVIDER_ID = "dot-for-paseo";
export const PROVIDER_LABEL = "Dot for Paseo";
export const PROVIDER_DESCRIPTION = "닷 (Dot): chat, code review and plain-sentence direct work provider";

export const UNCONFIGURED_MESSAGE =
  "Dot for Paseo is not set up. Open the plugin settings and fill in python, config and lang.";
export const START_FAILED_MESSAGE =
  "Dot for Paseo could not start. Check python and config in the plugin settings.";

export type DotField = "python" | "config" | "lang";

/** Fixed text that names only the wrong settings, never their values. */
export function unconfiguredMessage(fields: readonly DotField[]): string {
  if (fields.length === 0) return UNCONFIGURED_MESSAGE;
  return `Dot for Paseo is not set up. Fix these plugin settings: ${fields.join(", ")}.`;
}

const SCRUBBED_ENV = ["PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE"];

export interface DotValues {
  python?: unknown;
  config?: unknown;
  lang?: unknown;
  /** Only the boolean true turns the per-send confirmation on. Anything else means off. */
  confirm?: unknown;
}

export interface DotLaunchPlan {
  command: string;
  args: string[];
}

export type DotCheck =
  | { ok: true; plan: DotLaunchPlan }
  | { ok: false; reason: DotField; fields: DotField[] };

export type IsFile = (candidate: string) => boolean;

export function defaultIsFile(candidate: string): boolean {
  try {
    return statSync(candidate).isFile();
  } catch {
    return false;
  }
}

function usablePath(value: unknown, isFile: IsFile): value is string {
  return (
    typeof value === "string" &&
    value.length > 0 &&
    !value.includes("\0") &&
    path.isAbsolute(value) &&
    isFile(value)
  );
}

/** Validates the three settings. The failure result carries field names only. */
export function checkDotSettings(values: DotValues, isFile: IsFile = defaultIsFile): DotCheck {
  const fields: DotField[] = [];
  if (!usablePath(values.python, isFile)) fields.push("python");
  if (!usablePath(values.config, isFile)) fields.push("config");
  if (values.lang !== "ko" && values.lang !== "en") fields.push("lang");
  if (fields.length > 0) return { ok: false, reason: fields[0]!, fields };
  const python = values.python as string;
  return {
    ok: true,
    plan: {
      command: python,
      args: [
        "-I", "-m", "dot_bridge.paseo_acp", "--config", values.config as string, "--lang", values.lang as string, "--chat-only",
        ...(values.confirm === true ? ["--confirm"] : []),
      ],
    },
  };
}

/** The full argument vector, executable first. */
export function dotCommand(plan: DotLaunchPlan): string[] {
  return [plan.command, ...plan.args];
}

/** Copy of the environment without Python module-search overrides (case-insensitive). */
export function scrubEnv(env: Readonly<Record<string, string>>): Record<string, string> {
  const blocked = new Set(SCRUBBED_ENV);
  const out: Record<string, string> = {};
  for (const [key, value] of Object.entries(env)) {
    if (!blocked.has(key.toUpperCase())) out[key] = value;
  }
  return out;
}

export interface SettingsReader {
  read(): Promise<
    | { status: "ready"; values: DotValues }
    | { status: "invalid" | "error"; [key: string]: unknown }
  >;
}

export interface LaunchLike {
  command: string;
  args: string[];
  env: Record<string, string>;
}

export interface ConnectRequestLike {
  launch?: LaunchLike;
}

export interface ConnectionLike {
  readonly version: number;
  readonly capabilities: readonly string[];
  send(input: unknown): Promise<void>;
  onEvent(listener: (event: unknown) => void): () => void;
  close(): Promise<void>;
}

export interface TemplateLike {
  catalogRefresh?: unknown;
  launchWrap?: boolean;
}

/** Where the installer writes the fallback settings (%LOCALAPPDATA%\DotForPaseo\paseo.json). */
export function defaultFallbackPath(env: Readonly<Record<string, string | undefined>> = process.env): string | undefined {
  const base = env.LOCALAPPDATA;
  return base && path.isAbsolute(base) ? path.join(base, "DotForPaseo", "paseo.json") : undefined;
}

/** Reads the installer's paseo.json. Anything unexpected gives undefined; contents are never reported. */
export function readFallbackFile(file: string | undefined = defaultFallbackPath()): DotValues | undefined {
  if (!file) return undefined;
  try {
    const data: unknown = JSON.parse(readFileSync(file, { encoding: "utf8" }).replace(/^﻿/, ""));
    if (!data || typeof data !== "object" || Array.isArray(data)) return undefined;
    const { python, config, lang, confirm } = data as Record<string, unknown>;
    return confirm === undefined ? { python, config, lang } : { python, config, lang, confirm };
  } catch {
    return undefined;
  }
}

const blank = (value: unknown) => value === undefined || value === null || value === "";

export interface DotDeps<Request extends ConnectRequestLike, Connection extends ConnectionLike> {
  settings: SettingsReader;
  /** Builds the ACP registration for a fixed command (the SDK's runAcpProvider). */
  runAcp(options: {
    id: string;
    label: string;
    description?: string;
    icon?: string;
    command: [string, ...string[]];
  }): TemplateLike & { connect(request: Request): Promise<Connection> };
  isFile?: IsFile;
  /** Settings from the installer file, used only while python and config are both empty in the UI. */
  fallback?: () => DotValues | undefined;
  baseEnv?: () => Record<string, string>;
  icon?: string;
}

async function readCheck(deps: {
  settings: SettingsReader;
  isFile?: IsFile;
  fallback?: () => DotValues | undefined;
}): Promise<DotCheck> {
  let state;
  try {
    state = await deps.settings.read();
  } catch {
    return { ok: false, reason: "python", fields: [] };
  }
  if (state.status !== "ready") return { ok: false, reason: "python", fields: [] };
  const isFile = deps.isFile ?? defaultIsFile;
  const ui = checkDotSettings(state.values, isFile);
  if (ui.ok || !blank(state.values.python) || !blank(state.values.config)) return ui;
  // Both paths are empty in the UI: the installer's file may supply all three settings.
  let file: DotValues | undefined;
  try {
    file = (deps.fallback ?? readFallbackFile)();
  } catch {
    file = undefined;
  }
  if (!file) return ui;
  // The screen switch still applies when the paths come from the installer file.
  const fromFile = checkDotSettings({ ...file, confirm: state.values.confirm === true || file.confirm === true }, isFile);
  return fromFile.ok ? fromFile : ui;
}

function processEnv(): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (value !== undefined) out[key] = value;
  }
  return out;
}

type Json = Record<string, unknown>;

/**
 * session.open carries the session's env and Paseo's MCP servers. The ACP shim merges that env
 * over the launch env, so scrub it here, and hand Dot no MCP servers at all.
 */
export function sanitizeInput(input: unknown): unknown {
  const message = input as Json | null;
  if (!message || message.type !== "session.open") return input;
  const config = (message.config ?? {}) as Json;
  return {
    ...message,
    config: {
      ...config,
      env: scrubEnv((config.env ?? {}) as Record<string, string>),
      mcpServers: {},
    },
  };
}

function guardConnection<Connection extends ConnectionLike>(
  connection: Connection,
  secrets: readonly string[],
): Connection {
  const hides = (value: unknown) =>
    typeof value === "string" && secrets.some((secret) => secret && value.includes(secret));
  const guarded = {
    get version() {
      return connection.version;
    },
    get capabilities() {
      return connection.capabilities;
    },
    async send(input: unknown) {
      try {
        await connection.send(sanitizeInput(input));
      } catch {
        throw new Error(START_FAILED_MESSAGE);
      }
    },
    onEvent(listener: (event: unknown) => void) {
      return connection.onEvent((event) => {
        const error = (event as { error?: { message?: unknown } } | null)?.error;
        if (error && hides(error.message)) {
          listener({ ...(event as Json), error: { ...error, message: START_FAILED_MESSAGE } });
        } else {
          listener(event);
        }
      });
    },
    close: () => connection.close(),
  };
  return guarded as unknown as Connection;
}

/**
 * Registration for dot-for-paseo. It has no static `command`: the command comes from the plugin
 * settings and is re-read on every connect, so a changed setting applies to the next session.
 * Refresh mode and launch-wrap support come from the SDK's ACP registration.
 */
export function createDotProvider<Request extends ConnectRequestLike, Connection extends ConnectionLike>(
  deps: DotDeps<Request, Connection>,
) {
  const base = {
    id: PROVIDER_ID,
    label: PROVIDER_LABEL,
    description: PROVIDER_DESCRIPTION,
    ...(deps.icon ? { icon: deps.icon } : {}),
  };
  // Only used to inherit the SDK's catalogRefresh and launchWrap; never connected.
  const template = deps.runAcp({ ...base, command: ["dot-for-paseo-template"] });
  return {
    ...base,
    ...(template.catalogRefresh !== undefined ? { catalogRefresh: template.catalogRefresh } : {}),
    ...(template.launchWrap !== undefined ? { launchWrap: template.launchWrap } : {}),
    /** The catalog changes only when the command does, so key it on the validated command. */
    async getCatalogCacheKey() {
      const check = await readCheck(deps);
      if (!check.ok) return undefined;
      return createHash("sha256").update(JSON.stringify(["dot-for-paseo/1", dotCommand(check.plan)])).digest("hex");
    },
    async status() {
      const check = await readCheck(deps);
      return check.ok
        ? ({ available: true } as const)
        : ({ available: false, diagnostic: unconfiguredMessage(check.fields) } as const);
    },
    async connect(request: Request): Promise<Connection> {
      const check = await readCheck(deps);
      if (!check.ok) throw new Error(unconfiguredMessage(check.fields));
      const command = dotCommand(check.plan) as [string, ...string[]];
      const inner = deps.runAcp({ ...base, command });
      const env = scrubEnv(request.launch?.env ?? (deps.baseEnv ?? processEnv)());
      let connection: Connection;
      try {
        connection = await inner.connect({
          ...request,
          launch: { command: check.plan.command, args: check.plan.args, env },
        });
      } catch {
        throw new Error(START_FAILED_MESSAGE);
      }
      return guardConnection(connection, [check.plan.command, check.plan.args[4]!]);
    },
  };
}
