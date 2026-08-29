/**
 * Exercise the add-on direct-input picker and guarded Command Pilot UI in a
 * real headless Chromium page.
 *
 * The script starts an in-memory Home Assistant Core API double and the real
 * add-on server, drives the rendered UI over the Chrome DevTools Protocol,
 * and verifies the opaque direct-input references survive validate, save, and
 * reload. It uses only Node built-ins so it does not add a browser-test
 * dependency to the integration.
 */

import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

const TOOL_DIR = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(TOOL_DIR, "..");
const ADDON_DIR = join(REPO_ROOT, "addon", "auto_motion_lights");
const DEVICE_ID = "lutron-pico-kitchen";
const ACTIVATE_SOURCE = "direct_lutron_on_press";
const TURN_OFF_SOURCE = "direct_lutron_off_press";
const CATALOG_REVISION = "catalog-revision-1";

const delay = (milliseconds) =>
  new Promise((resolvePromise) => setTimeout(resolvePromise, milliseconds));

const progress = (message) => process.stderr.write(`[browser-qa] ${message}\n`);

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

async function listen(server) {
  await new Promise((resolvePromise, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolvePromise);
  });
  return server.address().port;
}

async function unusedPort() {
  const server = createServer();
  const port = await listen(server);
  await new Promise((resolvePromise) => server.close(resolvePromise));
  return port;
}

async function waitFor(check, description, timeoutMilliseconds = 12_000) {
  const deadline = Date.now() + timeoutMilliseconds;
  let lastError;
  while (Date.now() < deadline) {
    try {
      const result = await check();
      if (result) return result;
    } catch (error) {
      lastError = error;
    }
    await delay(75);
  }
  throw new Error(
    `Timed out waiting for ${description}${lastError ? `: ${lastError.message}` : ""}`,
  );
}

async function readBody(request) {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  if (!chunks.length) return {};
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

function sendJson(response, status, body) {
  const bytes = Buffer.from(JSON.stringify(body));
  response.writeHead(status, {
    "Content-Type": "application/json",
    "Content-Length": bytes.length,
  });
  response.end(bytes);
}

function createCoreDouble(observed) {
  let rules = [];
  let pilotArmed = false;
  let pilotRuleId = null;
  let challengeSequence = 0;
  const challenges = new Map();

  function pilotPayload(includeRules) {
    const selectedRule = rules.find((item) => item.rule_id === pilotRuleId);
    const payload = {
      schema_version: 1,
      command_dispatch_available: true,
      mode: pilotArmed ? "command_pilot_armed" : "shadow_only",
      pilot: {
        armed: pilotArmed,
        rule_id: pilotRuleId,
        name: selectedRule?.name ?? null,
        expires_at: pilotArmed ? "2026-08-29T20:15:00+00:00" : null,
        command_count: 0,
        last_error: null,
      },
    };
    if (!includeRules) return payload;
    challenges.clear();
    payload.rules = rules.map((rule) => {
      const summary = {
        rule_id: rule.rule_id,
        name: rule.name,
        revision: rule.revision,
        armed: pilotArmed && pilotRuleId === rule.rule_id,
        arm_available: !pilotArmed,
      };
      if (!pilotArmed) {
        const token = `browser-challenge-${++challengeSequence}`;
        challenges.set(rule.rule_id, token);
        summary.arm_challenge = token;
        summary.arm_challenge_expires_in_seconds = 120;
      }
      return summary;
    });
    return payload;
  }

  return createServer(async (request, response) => {
    try {
      assert(
        request.headers.authorization === "Bearer browser-qa-token",
        "add-on did not keep the Supervisor token server-side",
      );
      assert(
        request.headers["x-auto-motion-lights-user-id"] === "browser-qa-admin",
        "add-on did not forward the authenticated administrator identity",
      );
      const url = new URL(request.url, "http://127.0.0.1");
      const body = ["POST", "PUT", "DELETE"].includes(request.method)
        ? await readBody(request)
        : {};
      observed.push({ method: request.method, path: url.pathname, body });

      if (
        request.method === "GET" &&
        url.pathname === "/auto_motion_lights/catalog"
      ) {
        sendJson(response, 200, {
          areas: [{ area_id: "kitchen", name: "Kitchen" }],
          entities: [],
        });
        return;
      }
      if (
        request.method === "GET" &&
        url.pathname === "/auto_motion_lights/trigger_devices"
      ) {
        sendJson(response, 200, {
          schema_version: 1,
          devices: [
            {
              device_id: DEVICE_ID,
              name: "Kitchen Pico",
              area_id: "kitchen",
              family: "lutron_caseta_button",
              input_count: 2,
            },
          ],
          safety: {
            direct_inputs_only: true,
            physical_state_provenance: false,
            actions: false,
            services: false,
          },
        });
        return;
      }
      if (
        request.method === "GET" &&
        url.pathname === "/auto_motion_lights/device_triggers"
      ) {
        assert(url.searchParams.get("device_id") === DEVICE_ID, "wrong device selected");
        sendJson(response, 200, {
          schema_version: 1,
          device_id: DEVICE_ID,
          catalog_revision: CATALOG_REVISION,
          inputs: [
            {
              source_id: ACTIVATE_SOURCE,
              family: "lutron_caseta_button",
              label: "Kitchen Pico - On - Press",
              gesture: "press",
              state_provenance: "not_available",
            },
            {
              source_id: TURN_OFF_SOURCE,
              family: "lutron_caseta_button",
              label: "Kitchen Pico - Off - Press",
              gesture: "press",
              state_provenance: "not_available",
            },
          ],
          safety: {
            direct_inputs_only: true,
            physical_state_provenance: false,
            actions: false,
          },
        });
        return;
      }
      if (
        request.method === "GET" &&
        url.pathname === "/auto_motion_lights/rules"
      ) {
        sendJson(response, 200, { rules });
        return;
      }
      if (
        request.method === "GET" &&
        url.pathname === "/auto_motion_lights/pilot"
      ) {
        sendJson(response, 200, pilotPayload(true));
        return;
      }
      if (
        request.method === "POST" &&
        url.pathname === "/auto_motion_lights/rules/validate"
      ) {
        observed.validation = body;
        sendJson(response, 200, { valid: true, warnings: [] });
        return;
      }
      if (
        request.method === "POST" &&
        url.pathname === "/auto_motion_lights/rules"
      ) {
        observed.create = body;
        const rule = {
          rule_id: "kitchen-shadow",
          name: body.draft.name,
          revision: "rule-revision-1",
          config: body.draft,
          direct_inputs: body.direct_inputs,
          warnings: [],
        };
        rules = [rule];
        sendJson(response, 201, { rule_id: rule.rule_id, rule });
        return;
      }
      const pilotAction = url.pathname.match(
        /^\/auto_motion_lights\/rules\/([A-Za-z0-9._-]+)\/pilot\/(arm|disarm)$/,
      );
      if (request.method === "POST" && pilotAction) {
        const [, ruleId, action] = pilotAction;
        const rule = rules.find((item) => item.rule_id === ruleId);
        assert(rule, "pilot action selected an unknown rule");
        if (action === "arm") {
          assert(!pilotArmed, "pilot was armed twice");
          assert(body.expected_revision === rule.revision, "wrong pilot revision");
          assert(body.confirm_name === rule.name, "wrong pilot confirmation name");
          assert(
            body.arm_challenge === challenges.get(ruleId),
            "wrong or stale pilot challenge",
          );
          assert(body.acknowledge_live_commands === true, "live command acknowledgement missing");
          assert(
            body.acknowledge_old_controller_disarmed === true,
            "old controller acknowledgement missing",
          );
          assert(body.acknowledge_verified_backup === true, "backup acknowledgement missing");
          observed.arm = body;
          pilotArmed = true;
          pilotRuleId = ruleId;
          challenges.clear();
        } else {
          assert(body.confirm_disarm === true, "disarm confirmation missing");
          observed.disarm = body;
          pilotArmed = false;
          pilotRuleId = null;
        }
        sendJson(response, 200, pilotPayload(false));
        return;
      }
      if (
        request.method === "GET" &&
        url.pathname === "/auto_motion_lights/events"
      ) {
        sendJson(response, 200, { events: [] });
        return;
      }
      sendJson(response, 404, { error: "Core API double has no such route" });
    } catch (error) {
      sendJson(response, 500, { error: error.message });
    }
  });
}

function pythonExecutable() {
  if (process.env.PYTHON) return process.env.PYTHON;
  const candidate =
    process.platform === "win32"
      ? join(REPO_ROOT, ".venv", "Scripts", "python.exe")
      : join(REPO_ROOT, ".venv", "bin", "python");
  return existsSync(candidate) ? candidate : "python";
}

function chromeExecutable() {
  if (process.env.CHROME_PATH) return process.env.CHROME_PATH;
  const candidates =
    process.platform === "win32"
      ? [
          "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
          "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
        ]
      : process.platform === "darwin"
        ? ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
        : ["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"];
  const candidate = candidates.find(existsSync);
  if (!candidate) throw new Error("Set CHROME_PATH to a Chromium-family browser");
  return candidate;
}

class CdpClient {
  constructor(webSocketUrl) {
    this.nextId = 1;
    this.pending = new Map();
    this.listeners = new Map();
    this.socket = new WebSocket(webSocketUrl);
  }

  async connect() {
    let timeoutId;
    try {
      await Promise.race([
        new Promise((resolvePromise, reject) => {
        this.socket.addEventListener("open", resolvePromise, { once: true });
        this.socket.addEventListener("error", reject, { once: true });
        }),
        new Promise((_, reject) => {
          timeoutId = setTimeout(
            () => reject(new Error("Timed out opening the Chrome DevTools WebSocket")),
            12_000,
          );
        }),
      ]);
    } finally {
      clearTimeout(timeoutId);
    }
    this.socket.addEventListener("message", (event) => {
      const message = JSON.parse(event.data);
      if (message.id) {
        const waiter = this.pending.get(message.id);
        if (!waiter) return;
        this.pending.delete(message.id);
        if (message.error) waiter.reject(new Error(message.error.message));
        else waiter.resolve(message.result);
        return;
      }
      for (const listener of this.listeners.get(message.method) || []) {
        listener(message.params || {});
      }
    });
    this.socket.addEventListener("close", () => {
      for (const waiter of this.pending.values()) {
        waiter.reject(new Error("Chrome DevTools WebSocket closed"));
      }
      this.pending.clear();
    });
  }

  on(method, listener) {
    const listeners = this.listeners.get(method) || [];
    listeners.push(listener);
    this.listeners.set(method, listeners);
  }

  call(method, params = {}) {
    const id = this.nextId++;
    let timeoutId;
    const promise = new Promise((resolvePromise, reject) => {
      this.pending.set(id, { resolve: resolvePromise, reject });
    });
    this.socket.send(JSON.stringify({ id, method, params }));
    return Promise.race([
      promise,
      new Promise((_, reject) => {
        timeoutId = setTimeout(() => {
          this.pending.delete(id);
          reject(new Error(`Timed out waiting for Chrome DevTools ${method}`));
        }, 12_000);
      }),
    ]).finally(() => clearTimeout(timeoutId));
  }

  close() {
    this.socket.close();
  }
}

async function evaluate(client, expression) {
  const result = await client.call("Runtime.evaluate", {
    expression,
    awaitPromise: true,
    returnByValue: true,
  });
  if (result.exceptionDetails) {
    throw new Error(
      result.exceptionDetails.exception?.description ||
        result.exceptionDetails.text ||
        "browser evaluation failed",
    );
  }
  return result.result.value;
}

async function waitForBrowser(client, expression, description) {
  return waitFor(
    async () => {
      const result = await evaluate(client, expression);
      return result || false;
    },
    description,
  );
}

async function stopProcess(child) {
  if (!child || child.exitCode !== null) return;
  child.kill();
  await Promise.race([
    new Promise((resolvePromise) => child.once("exit", resolvePromise)),
    delay(2_000),
  ]);
  if (child.exitCode === null) {
    child.kill("SIGKILL");
    await Promise.race([
      new Promise((resolvePromise) => child.once("exit", resolvePromise)),
      delay(2_000),
    ]);
  }
}

async function main() {
  const observed = [];
  const coreServer = createCoreDouble(observed);
  const corePort = await listen(coreServer);
  const addonPort = await unusedPort();
  const debugPort = await unusedPort();
  const profileDirectory = await mkdtemp(join(tmpdir(), "aml-picker-qa-"));
  let addonProcess;
  let chromeProcess;
  let client;
  let addonOutput = "";
  let chromeOutput = "";

  try {
    addonProcess = spawn(pythonExecutable(), ["server.py"], {
      cwd: ADDON_DIR,
      env: {
        ...process.env,
        PORT: String(addonPort),
        AML_DEV_MODE: "1",
        AML_DEV_USER_ID: "browser-qa-admin",
        SUPERVISOR_TOKEN: "browser-qa-token",
        CORE_API: `http://127.0.0.1:${corePort}`,
      },
      stdio: ["ignore", "pipe", "pipe"],
    });
    for (const stream of [addonProcess.stdout, addonProcess.stderr]) {
      stream.on("data", (chunk) => {
        addonOutput = `${addonOutput}${chunk}`.slice(-8_000);
      });
    }
    await waitFor(
      async () => (await fetch(`http://127.0.0.1:${addonPort}/health`)).ok,
      "the add-on health endpoint",
    );
    progress("add-on and Core double are ready");

    const chromeArguments = [
        "--headless=new",
        // This harness loads only its own loopback QA server. Chrome 151 on the
        // managed Windows host otherwise exits its GPU child with ACCESS_DENIED.
        ...(process.platform === "win32" ? ["--no-sandbox"] : []),
        "--disable-gpu",
        "--disable-background-networking",
        "--no-first-run",
        "--no-default-browser-check",
        "--remote-allow-origins=*",
        `--remote-debugging-port=${debugPort}`,
        `--user-data-dir=${profileDirectory}`,
        "about:blank",
      ];
    chromeProcess = spawn(
      chromeExecutable(),
      chromeArguments,
      { stdio: ["ignore", "pipe", "pipe"] },
    );
    for (const stream of [chromeProcess.stdout, chromeProcess.stderr]) {
      stream.on("data", (chunk) => {
        chromeOutput = `${chromeOutput}${chunk}`.slice(-8_000);
      });
    }
    await waitFor(
      async () => (await fetch(`http://127.0.0.1:${debugPort}/json/version`)).ok,
      "Chrome DevTools",
    );
    progress("Chrome DevTools is ready");
    const target = await fetch(
      `http://127.0.0.1:${debugPort}/json/new?${encodeURIComponent(`http://127.0.0.1:${addonPort}/`)}`,
      { method: "PUT" },
    ).then((response) => response.json());
    client = new CdpClient(target.webSocketDebuggerUrl);
    await client.connect();
    progress("connected to the browser page");
    const browserErrors = [];
    client.on("Runtime.exceptionThrown", ({ exceptionDetails }) => {
      browserErrors.push(exceptionDetails.exception?.description || exceptionDetails.text);
    });
    client.on("Runtime.consoleAPICalled", ({ type, args }) => {
      if (type === "error") browserErrors.push(args.map((arg) => arg.value).join(" "));
    });
    await client.call("Runtime.enable");
    await client.call("Page.enable");

    await waitForBrowser(
      client,
      `document.readyState === "complete" && [...document.querySelectorAll("#rule-area option")].some((item) => item.value === "kitchen")`,
      "the area selector",
    );
    progress("area selector loaded");
    await evaluate(
      client,
      `(() => {
        const area = document.querySelector("#rule-area");
        for (const option of area.options) option.selected = option.value === "kitchen";
        area.dispatchEvent(new Event("change", { bubbles: true }));
        document.querySelector("#rule-name").value = "Kitchen picker QA";
        return true;
      })()`,
    );
    await waitForBrowser(
      client,
      `[...document.querySelectorAll("#direct-device option")].some((item) => item.value === "${DEVICE_ID}")`,
      "the filtered direct-input device",
    );
    progress("filtered device loaded");
    await evaluate(
      client,
      `(() => {
        const device = document.querySelector("#direct-device");
        device.value = "${DEVICE_ID}";
        device.dispatchEvent(new Event("change", { bubbles: true }));
        return true;
      })()`,
    );
    await waitForBrowser(
      client,
      `[...document.querySelectorAll("#direct-source option")].some((item) => item.value === "${TURN_OFF_SOURCE}")`,
      "the Home Assistant device-trigger choices",
    );
    progress("device gestures loaded");
    const pickerSnapshot = await evaluate(
      client,
      `(() => {
        const source = document.querySelector("#direct-source");
        source.value = "${ACTIVATE_SOURCE}";
        document.querySelector("#direct-add-activation").click();
        source.value = "${TURN_OFF_SOURCE}";
        document.querySelector("#direct-add-turn-off").click();
        return {
          selected: source.value,
          options: [...source.options].map((item) => item.value),
          payload: directInputsPayload(),
          activationText: document.querySelector("#direct-activation").textContent,
          turnOffText: document.querySelector("#direct-turn-off").textContent,
          status: document.querySelector("#direct-input-status").textContent,
        };
      })()`,
    );
    assert(
      pickerSnapshot.payload.activation.length === 1 &&
        pickerSnapshot.payload.turn_off.length === 1,
      `picker buttons did not retain both lanes: ${JSON.stringify(pickerSnapshot)}`,
    );
    await evaluate(client, `document.querySelector("#validate").click()`);
    await waitFor(
      () => observed.validation,
      "the browser-originated validation request",
    );
    await waitForBrowser(
      client,
      `document.querySelector("#save-status").textContent.includes("Draft is valid")`,
      "the successful validation message",
    );
    progress("draft validation completed");
    await evaluate(client, `document.querySelector("#save").click()`);
    await waitFor(() => observed.create, "the browser-originated create request");

    const expectedActivate = {
      device_id: DEVICE_ID,
      source_id: ACTIVATE_SOURCE,
      catalog_revision: CATALOG_REVISION,
    };
    const expectedTurnOff = {
      device_id: DEVICE_ID,
      source_id: TURN_OFF_SOURCE,
      catalog_revision: CATALOG_REVISION,
    };
    assert(
      JSON.stringify(observed.validation.direct_inputs.activation) ===
        JSON.stringify([expectedActivate]),
      `validation did not send the opaque Activate reference: ${JSON.stringify(observed.validation.direct_inputs)}`,
    );
    assert(
      JSON.stringify(observed.create.direct_inputs.turn_off) ===
        JSON.stringify([expectedTurnOff]),
      `save did not send the opaque Turn Off reference: ${JSON.stringify(observed.create.direct_inputs)}`,
    );
    assert(
      !JSON.stringify(observed.create.direct_inputs).includes("platform"),
      "the browser sent a raw Home Assistant trigger config",
    );
    await waitForBrowser(
      client,
      `document.querySelector("#rule-select").value === "kitchen-shadow" &&
       document.querySelector("#direct-activation").textContent.includes("Kitchen Pico") &&
       document.querySelector("#direct-turn-off").textContent.includes("Kitchen Pico") &&
       !document.querySelector("#direct-input-repair").textContent`,
      "the saved direct inputs to reload without a repair warning",
    );
    progress("save and reload completed");
    await waitForBrowser(
      client,
      `[...document.querySelectorAll("#pilot-rule option")].some((item) => item.value === "kitchen-shadow")`,
      "the saved rule to appear in Command Pilot",
    );
    await evaluate(
      client,
      `(() => {
        const rule = document.querySelector("#pilot-rule");
        rule.value = "kitchen-shadow";
        rule.dispatchEvent(new Event("change", { bubbles: true }));
        const name = document.querySelector("#pilot-name");
        name.value = "Kitchen picker QA";
        name.dispatchEvent(new Event("input", { bubbles: true }));
        for (const id of ["#pilot-ack-live", "#pilot-ack-old", "#pilot-ack-backup"]) {
          const checkbox = document.querySelector(id);
          checkbox.checked = true;
          checkbox.dispatchEvent(new Event("input", { bubbles: true }));
        }
        return true;
      })()`,
    );
    await waitForBrowser(
      client,
      `document.querySelector("#pilot-arm").disabled === false`,
      "the fully acknowledged arm button",
    );
    await evaluate(client, `document.querySelector("#pilot-arm").click()`);
    await waitFor(() => observed.arm, "the one browser-originated arm request");
    await waitForBrowser(
      client,
      `document.querySelector("#pilot-status").textContent.includes("ARMED for Kitchen picker QA") &&
       document.querySelector("#pilot-disarm").disabled === false &&
       document.querySelector("#save").disabled === true`,
      "armed status with emergency Disarm available",
    );
    progress("Command Pilot armed with Disarm available");
    await evaluate(client, `document.querySelector("#pilot-disarm").click()`);
    await waitFor(() => observed.disarm, "the one browser-originated disarm request");
    await waitForBrowser(
      client,
      `document.querySelector("#pilot-status").textContent.includes("Unarmed") &&
       document.querySelector("#pilot-disarm").disabled === true &&
       document.querySelector("#save").disabled === false`,
      "the Command Pilot to return to unarmed state",
    );
    progress("Command Pilot disarmed");
    assert(
      observed.filter(
        (item) => item.method === "POST" && item.path.endsWith("/pilot/arm"),
      ).length === 1,
      "the UI retried or duplicated the arm request",
    );
    assert(
      observed.filter(
        (item) => item.method === "POST" && item.path.endsWith("/pilot/disarm"),
      ).length === 1,
      "the UI retried or duplicated the disarm request",
    );
    assert(browserErrors.length === 0, `browser errors: ${browserErrors.join(" | ")}`);

    console.log(
      JSON.stringify(
        {
          ok: true,
          flow: [
            "area",
            "device",
            "gesture",
            "activate-and-turn-off",
            "validate",
            "save",
            "reload",
            "pilot-arm",
            "armed-disarm-available",
            "pilot-disarm",
          ],
          direct_inputs: observed.create.direct_inputs,
          raw_trigger_config_exposed: false,
          browser_errors: browserErrors.length,
        },
        null,
        2,
      ),
    );
  } catch (error) {
    if (addonOutput.trim()) process.stderr.write(`Add-on output:\n${addonOutput}\n`);
    if (chromeOutput.trim()) process.stderr.write(`Chrome output:\n${chromeOutput}\n`);
    throw error;
  } finally {
    client?.close();
    await stopProcess(chromeProcess);
    await stopProcess(addonProcess);
    await new Promise((resolvePromise) => coreServer.close(resolvePromise));
    const resolvedProfile = resolve(profileDirectory);
    const resolvedTemp = `${resolve(tmpdir())}${sep}`;
    if (resolvedProfile.startsWith(resolvedTemp)) {
      await rm(resolvedProfile, {
        recursive: true,
        force: true,
        maxRetries: 10,
        retryDelay: 100,
      });
    }
  }
}

await main();
