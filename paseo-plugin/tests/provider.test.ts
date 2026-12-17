import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import {
  START_FAILED_MESSAGE,
  UNCONFIGURED_MESSAGE,
  checkDotSettings,
  createDotProvider,
  defaultFallbackPath,
  dotCommand,
  readFallbackFile,
  scrubEnv,
  unconfiguredMessage,
} from "../server/provider.ts";

const root = path.resolve(path.sep, "opt", "secret-user-name");
const python = path.join(root, "venv", "python.exe");
const config = path.join(root, "chat.toml");
const present = new Set([python, config]);
const isFile = (candidate: string) => present.has(candidate);

function fakeConnection(sent: unknown[] = [], listeners: Array<(event: unknown) => void> = []) {
  return {
    version: 1,
    capabilities: ["x"],
    async send(input: unknown) {
      sent.push(input);
    },
    onEvent(listener: (event: unknown) => void) {
      listeners.push(listener);
      return () => undefined;
    },
    async close() {},
  };
}

test("command is exactly the specified array", () => {
  const check = checkDotSettings({ python, config, lang: "ko" }, isFile);
  assert.ok(check.ok);
  assert.deepEqual(dotCommand(check.plan), [
    python, "-I", "-m", "dot_bridge.paseo_acp", "--config", config, "--lang", "ko", "--chat-only",
  ]);
});

test("lang accepts only ko and en", () => {
  assert.ok(checkDotSettings({ python, config, lang: "en" }, isFile).ok);
  for (const lang of ["", "fr", "KO", "ko ", undefined, 3]) {
    assert.deepEqual(checkDotSettings({ python, config, lang }, isFile), { ok: false, reason: "lang", fields: ["lang"] });
  }
});

test("bad python or config is rejected", () => {
  const cases: Array<[Record<string, unknown>, string]> = [
    [{ python: "", config, lang: "en" }, "python"],
    [{ python: "python.exe", config, lang: "en" }, "python"],
    [{ python: path.join(root, "missing.exe"), config, lang: "en" }, "python"],
    [{ python: `${python}\0x`, config, lang: "en" }, "python"],
    [{ python: 5, config, lang: "en" }, "python"],
    [{ python, config: "chat.toml", lang: "en" }, "config"],
    [{ python, config: path.join(root, "missing.toml"), lang: "en" }, "config"],
    [{ python, config: undefined, lang: "en" }, "config"],
  ];
  for (const [values, reason] of cases) {
    const result = checkDotSettings(values, isFile);
    assert.ok(!result.ok);
    assert.equal(result.reason, reason);
  }
});

test("scrubEnv removes the four Python variables in any case", () => {
  const out = scrubEnv({
    PATH: "/bin", PYTHONPATH: "a", PYTHONHOME: "b", PYTHONSTARTUP: "c", PYTHONUSERBASE: "d",
    pythonpath: "e", KEEP: "1",
  });
  assert.deepEqual(out, { PATH: "/bin", KEEP: "1" });
});

function harness(values: Record<string, unknown>, status: "ready" | "invalid" = "ready") {
  const launches: unknown[] = [];
  const commands: unknown[] = [];
  const logs: string[] = [];
  const original = { log: console.log, error: console.error, warn: console.warn };
  for (const name of ["log", "error", "warn"] as const) {
    console[name] = (...args: unknown[]) => void logs.push(args.join(" "));
  }
  const restore = () => Object.assign(console, original);
  const provider = createDotProvider({
    settings: { read: async () => ({ status, values }) },
    isFile,
    baseEnv: () => ({ PATH: "/bin", PYTHONPATH: "x" }),
    runAcp: (options) => {
      commands.push(options.command);
      return { connect: async (request) => (launches.push(request.launch), fakeConnection()) };
    },
  });
  return { provider, launches, commands, logs, restore };
}

test("connect launches with the exact command, no shell, scrubbed env", async () => {
  const h = harness({ python, config, lang: "en" });
  try {
    const request = { launch: { command: "x", args: [], env: { PATH: "/p", PYTHONHOME: "h", PYTHONUSERBASE: "u" } } };
    assert.equal((await h.provider.connect(request)).version, 1);
    assert.deepEqual(h.commands.at(-1), [
      python, "-I", "-m", "dot_bridge.paseo_acp", "--config", config, "--lang", "en", "--chat-only",
    ]);
    assert.deepEqual(h.launches[0], {
      command: python,
      args: ["-I", "-m", "dot_bridge.paseo_acp", "--config", config, "--lang", "en", "--chat-only"],
      env: { PATH: "/p" },
    });
    assert.equal(JSON.stringify(h.launches[0]).includes("shell"), false);
  } finally {
    h.restore();
  }
});

test("connect without a daemon launch falls back to a scrubbed base env", async () => {
  const h = harness({ python, config, lang: "ko" });
  try {
    await h.provider.connect({});
    assert.deepEqual((h.launches[0] as { env: unknown }).env, { PATH: "/bin" });
  } finally {
    h.restore();
  }
});

test("unconfigured settings give a fixed message with no path or value", async () => {
  const secret = path.join(root, "nope.exe");
  const h = harness({ python: secret, config, lang: "en" });
  try {
    await assert.rejects(h.provider.connect({}), (error: Error) => {
      assert.equal(error.message, unconfiguredMessage(["python"]));
      return true;
    });
    assert.deepEqual(await h.provider.status(), { available: false, diagnostic: unconfiguredMessage(["python"]) });
    assert.equal(h.commands.length, 1, "only the template is built, never a real command");
    assert.equal(h.logs.join("\n").includes("secret-user-name"), false);
    assert.equal(UNCONFIGURED_MESSAGE.includes("secret-user-name"), false);
  } finally {
    h.restore();
  }
});

test("invalid or failing settings storage is treated as unconfigured", async () => {
  const bad = harness({ python, config, lang: "en" }, "invalid");
  try {
    assert.equal((await bad.provider.status()).available, false);
  } finally {
    bad.restore();
  }
  const throwing = createDotProvider({
    settings: { read: async () => { throw new Error(`boom ${python}`); } },
    isFile,
    runAcp: () => ({ connect: async () => fakeConnection() }),
  });
  await assert.rejects(throwing.connect({}), { message: UNCONFIGURED_MESSAGE });
  assert.equal(JSON.stringify(await throwing.status()).includes("secret-user-name"), false);
});

test("settings are read on every connect", async () => {
  let values: Record<string, unknown> = { python, config, lang: "en" };
  const seen: unknown[] = [];
  const provider = createDotProvider({
    settings: { read: async () => ({ status: "ready" as const, values }) },
    isFile,
    baseEnv: () => ({}),
    runAcp: (options) => ({ connect: async () => (seen.push(options.command.at(7)), fakeConnection()) }),
  });
  await provider.connect({});
  values = { ...values, lang: "ko" };
  await provider.connect({});
  assert.deepEqual(seen, ["en", "ko"]);
});

test("message names the wrong fields only", () => {
  assert.equal(
    unconfiguredMessage(["python", "lang"]),
    "Dot for Paseo is not set up. Fix these plugin settings: python, lang.",
  );
  const bad = checkDotSettings({ python: "rel", config: path.join(root, "missing.toml"), lang: "zz" }, isFile);
  assert.ok(!bad.ok);
  assert.deepEqual(bad.fields, ["python", "config", "lang"]);
});

test("registration inherits catalogRefresh and launchWrap from the SDK shim", async () => {
  const provider = createDotProvider({
    settings: { read: async () => ({ status: "ready" as const, values: { python, config, lang: "en" } }) },
    isFile,
    runAcp: () => ({ catalogRefresh: "on_demand", launchWrap: true, connect: async () => fakeConnection() }),
  });
  assert.equal(provider.catalogRefresh, "on_demand");
  assert.equal(provider.launchWrap, true);
  const key = await provider.getCatalogCacheKey();
  assert.match(String(key), /^[0-9a-f]{64}$/);
  assert.equal(String(key).includes("secret-user-name"), false);
});

test("catalog cache key follows the command and is empty when unconfigured", async () => {
  let values: Record<string, unknown> = { python, config, lang: "en" };
  const provider = createDotProvider({
    settings: { read: async () => ({ status: "ready" as const, values }) },
    isFile,
    runAcp: () => ({ connect: async () => fakeConnection() }),
  });
  const en = await provider.getCatalogCacheKey();
  values = { ...values, lang: "ko" };
  assert.notEqual(await provider.getCatalogCacheKey(), en);
  values = { python: "", config, lang: "ko" };
  assert.equal(await provider.getCatalogCacheKey(), undefined);
});

test("a failing inner connect is replaced by a fixed message without paths", async () => {
  const provider = createDotProvider({
    settings: { read: async () => ({ status: "ready" as const, values: { python, config, lang: "en" } }) },
    isFile,
    baseEnv: () => ({}),
    runAcp: () => ({
      connect: async () => {
        throw new Error(`spawn ${python} ENOENT`);
      },
    }),
  });
  await assert.rejects(provider.connect({}), (error: Error) => {
    assert.equal(error.message, START_FAILED_MESSAGE);
    assert.equal(error.message.includes("secret-user-name"), false);
    return true;
  });
});

test("send failures and error events are replaced by the fixed message", async () => {
  const listeners: Array<(event: unknown) => void> = [];
  const failing = { ...fakeConnection([], listeners), send: async (_input: unknown) => { throw new Error(`spawn ${python} ENOENT`); } };
  const provider = createDotProvider({
    settings: { read: async () => ({ status: "ready" as const, values: { python, config, lang: "en" } }) },
    isFile,
    baseEnv: () => ({}),
    runAcp: () => ({ connect: async () => failing }),
  });
  const connection = await provider.connect({});
  await assert.rejects(connection.send({ type: "x" }), { message: START_FAILED_MESSAGE });
  const seen: unknown[] = [];
  connection.onEvent((event) => seen.push(event));
  listeners[0]!({ type: "request.failed", error: { message: `cannot run ${config}` } });
  listeners[0]!({ type: "request.failed", error: { message: "other" } });
  assert.deepEqual(seen, [
    { type: "request.failed", error: { message: START_FAILED_MESSAGE } },
    { type: "request.failed", error: { message: "other" } },
  ]);
});

test("session.open loses Python env overrides and MCP servers; other inputs pass through", async () => {
  const sent: unknown[] = [];
  const provider = createDotProvider({
    settings: { read: async () => ({ status: "ready" as const, values: { python, config, lang: "en" } }) },
    isFile,
    baseEnv: () => ({}),
    runAcp: () => ({ connect: async () => fakeConnection(sent) }),
  });
  const connection = await provider.connect({});
  await connection.send({
    type: "session.open",
    sessionId: "s",
    config: {
      cwd: "/w",
      env: { PATH: "/p", PYTHONPATH: "bad", pythonhome: "bad", KEEP: "1" },
      mcpServers: { paseo: { type: "http", url: "http://x" } },
      wrap: ["w"],
    },
  });
  await connection.send({ type: "session.interrupt", sessionId: "s" });
  assert.deepEqual(sent[0], {
    type: "session.open",
    sessionId: "s",
    config: { cwd: "/w", env: { PATH: "/p", KEEP: "1" }, mcpServers: {}, wrap: ["w"] },
  });
  assert.deepEqual(sent[1], { type: "session.interrupt", sessionId: "s" });
});

function fallbackProvider(ui: Record<string, unknown>, file: Record<string, unknown> | undefined) {
  const commands: string[][] = [];
  const provider = createDotProvider({
    settings: { read: async () => ({ status: "ready" as const, values: ui }) },
    isFile,
    fallback: () => file,
    baseEnv: () => ({ PATH: "/bin" }),
    runAcp: (options) => {
      commands.push(options.command);
      return { connect: async () => fakeConnection() };
    },
  });
  return { provider, commands };
}

test("empty UI settings fall back to the installer file", async () => {
  const { provider, commands } = fallbackProvider({ python: "", config: "", lang: "en" }, { python, config, lang: "ko" });
  assert.deepEqual(await provider.status(), { available: true });
  await provider.connect({ launch: { command: "x", args: [], env: {} } });
  assert.deepEqual(commands.at(-1), [python, "-I", "-m", "dot_bridge.paseo_acp", "--config", config, "--lang", "ko", "--chat-only"]);
  assert.equal(typeof (await provider.getCatalogCacheKey()), "string");
});

test("UI settings win over the installer file", async () => {
  const other = path.join(root, "other.toml");
  const ui = { python, config, lang: "en" };
  const { provider, commands } = fallbackProvider(ui, { python, config: other, lang: "ko" });
  await provider.connect({ launch: { command: "x", args: [], env: {} } });
  assert.deepEqual(commands.at(-1), [python, "-I", "-m", "dot_bridge.paseo_acp", "--config", config, "--lang", "en", "--chat-only"]);
  // a half-filled UI does not borrow from the file either
  const half = fallbackProvider({ python, config: "", lang: "en" }, { python, config, lang: "ko" });
  const status = await half.provider.status();
  assert.equal(status.available, false);
  assert.match(String((status as { diagnostic?: string }).diagnostic), /config/);
});

test("a broken or invalid installer file leaves the fixed message without paths", async () => {
  for (const file of [undefined, { python: "rel", config, lang: "ko" }, { python, config: path.join(root, "missing.toml"), lang: "ko" }, { python, config, lang: "zz" }]) {
    const { provider } = fallbackProvider({ python: "", config: "", lang: "en" }, file);
    const status = await provider.status();
    assert.equal(status.available, false);
    const text = String((status as { diagnostic?: string }).diagnostic);
    assert.equal(text, unconfiguredMessage(["python", "config"]));
    assert.ok(!text.includes(root) && !text.includes("missing.toml"));
  }
});

test("a throwing fallback reader is treated as no file", async () => {
  const provider = createDotProvider({
    settings: { read: async () => ({ status: "ready" as const, values: { python: "", config: "", lang: "en" } }) },
    isFile,
    fallback: () => {
      throw new Error(`boom ${root}`);
    },
    runAcp: () => ({ connect: async () => fakeConnection() }),
  });
  const status = await provider.status();
  assert.equal(status.available, false);
  assert.ok(!String((status as { diagnostic?: string }).diagnostic).includes(root));
});

test("readFallbackFile parses the installer json, with or without a BOM, and rejects the rest", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "dot-fallback-"));
  try {
    const good = path.join(dir, "paseo.json");
    const body = JSON.stringify({ python: "p", config: "c", lang: "ko" });
    writeFileSync(good, body);
    assert.deepEqual(readFallbackFile(good), { python: "p", config: "c", lang: "ko" });
    writeFileSync(good, "﻿" + body);
    assert.deepEqual(readFallbackFile(good), { python: "p", config: "c", lang: "ko" });
    for (const bad of ["not json", "[]", "null", ""]) {
      writeFileSync(good, bad);
      assert.equal(readFallbackFile(good), undefined);
    }
    assert.equal(readFallbackFile(path.join(dir, "missing.json")), undefined);
    assert.equal(readFallbackFile(undefined), undefined);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("the fallback path is %LOCALAPPDATA%/DotForPaseo/paseo.json and needs an absolute base", () => {
  const base = path.resolve(path.sep, "x", "Local");
  assert.equal(defaultFallbackPath({ LOCALAPPDATA: base }), path.join(base, "DotForPaseo", "paseo.json"));
  assert.equal(defaultFallbackPath({}), undefined);
  assert.equal(defaultFallbackPath({ LOCALAPPDATA: "relative" }), undefined);
});

test("confirm adds --confirm at the end only when it is the boolean true", () => {
  const base = [python, "-I", "-m", "dot_bridge.paseo_acp", "--config", config, "--lang", "ko", "--chat-only"];
  const off = checkDotSettings({ python, config, lang: "ko" }, isFile);
  assert.ok(off.ok);
  assert.deepEqual(dotCommand(off.plan), base);
  for (const confirm of [false, undefined, null, "true", 1, "on"]) {
    const check = checkDotSettings({ python, config, lang: "ko", confirm }, isFile);
    assert.ok(check.ok);
    assert.deepEqual(dotCommand(check.plan), base);
  }
  const on = checkDotSettings({ python, config, lang: "ko", confirm: true }, isFile);
  assert.ok(on.ok);
  assert.deepEqual(dotCommand(on.plan), [...base, "--confirm"]);
});

test("confirm from the screen or the installer file reaches the launch command", async () => {
  const withScreen = fallbackProvider({ python: "", config: "", lang: "en", confirm: true }, { python, config, lang: "ko" });
  await withScreen.provider.connect({ launch: { command: "x", args: [], env: {} } });
  assert.equal(withScreen.commands.at(-1)?.at(-1), "--confirm");
  const withFile = fallbackProvider({ python: "", config: "", lang: "en", confirm: false }, { python, config, lang: "ko", confirm: true });
  await withFile.provider.connect({ launch: { command: "x", args: [], env: {} } });
  assert.equal(withFile.commands.at(-1)?.at(-1), "--confirm");
  const neither = fallbackProvider({ python: "", config: "", lang: "en" }, { python, config, lang: "ko" });
  await neither.provider.connect({ launch: { command: "x", args: [], env: {} } });
  assert.equal(neither.commands.at(-1)?.at(-1), "--chat-only");
});

test("readFallbackFile passes the optional confirm key through", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "dot-confirm-"));
  try {
    const file = path.join(dir, "paseo.json");
    writeFileSync(file, JSON.stringify({ python: "p", config: "c", lang: "ko", confirm: true }));
    assert.equal(readFallbackFile(file)?.confirm, true);
    writeFileSync(file, JSON.stringify({ python: "p", config: "c", lang: "ko" }));
    assert.equal(readFallbackFile(file)?.confirm, undefined);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
