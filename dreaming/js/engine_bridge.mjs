// Sandboxed workflow script runner for the local dreaming workflow engine.
//
// Runs under `node --permission --allow-fs-read=<this file> --disallow-code-generation-from-strings`.
// The model-written workflow script is executed inside a vm context that has no
// require/import/process/fetch/fs/console/setTimeout, only language built-ins and a
// `step` object built from context-realm functions. The only host capability the
// script can reach is a JSON-string JSON-RPC bridge (stdio) to the Python engine;
// the engine decides which agent names and options are allowed.

import vm from "node:vm";
import readline from "node:readline";

const pending = new Map();
let nextId = 1;

function writeLine(obj) {
  return new Promise((resolve) => {
    try {
      process.stdout.write(JSON.stringify(obj) + "\n", () => resolve());
    } catch (_err) {
      resolve();
    }
  });
}

function hostCall(method, paramsJson) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    pending.set(id, { resolve, reject });
    try {
      process.stdout.write(JSON.stringify({ type: "req", id, method, params: paramsJson }) + "\n");
    } catch (err) {
      pending.delete(id);
      reject(err);
    }
  });
}

const context = vm.createContext(Object.create(null), {
  name: "dreaming-workflow",
  codeGeneration: { strings: false, wasm: false },
});

// Node's vm context exposes a default `console`; remove it so the script can neither
// write raw bytes onto the JSON-RPC stdout stream nor probe host output.
try {
  vm.runInContext("delete globalThis.console;", context);
} catch (_err) {
  // ignore
}

// The step object is created INSIDE the vm context so its functions have the
// context's prototype chain (constructor.constructor cannot reach host Function,
// and string code generation is disabled there anyway). hostCall is captured in
// a closure and never exposed on the global object.
const INSTALL_STEP = `(hostCall) => {
  "use strict";
  const agent = (opts) => {
    if (opts === null || typeof opts !== "object" || Array.isArray(opts)) {
      return Promise.resolve({ ok: false, reason: "step.agent expects one object argument { agent, brief, schema? }" });
    }
    let json;
    try {
      json = JSON.stringify(opts);
    } catch (err) {
      return Promise.resolve({ ok: false, reason: "step.agent options are not JSON-serializable: " + String((err && err.message) || err) });
    }
    if (typeof json !== "string") {
      return Promise.resolve({ ok: false, reason: "step.agent options are not JSON-serializable" });
    }
    return new Promise((resolve) => {
      let hostPromise;
      try {
        hostPromise = hostCall("agent", json);
      } catch (err) {
        resolve({ ok: false, reason: "engine bridge error" });
        return;
      }
      hostPromise.then(
        (responseJson) => {
          let parsed;
          try {
            parsed = JSON.parse(responseJson);
          } catch (err) {
            resolve({ ok: false, reason: "engine returned an invalid response" });
            return;
          }
          if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
            const out = Object.assign({}, parsed);
            out.ok = parsed.ok === true;
            resolve(out);
          } else {
            resolve({ ok: false, reason: "engine returned an invalid response" });
          }
        },
        () => resolve({ ok: false, reason: "engine bridge error" })
      );
    });
  };

  const parallel = (items, fn) => {
    if (!Array.isArray(items)) {
      return Promise.reject(new TypeError("step.parallel expects an array of items"));
    }
    if (typeof fn !== "function") {
      return Promise.reject(new TypeError("step.parallel expects a function"));
    }
    return Promise.all(items.map((item, index) => Promise.resolve().then(() => fn(item, index))));
  };

  const workflow = async (def) => {
    if (def === null || typeof def !== "object" || Array.isArray(def)) {
      throw new TypeError("step.workflow expects an object { name, description, phases }");
    }
    if (!Array.isArray(def.phases)) {
      throw new TypeError("step.workflow expects phases: [...]");
    }
    let prevResults;
    for (let i = 0; i < def.phases.length; i++) {
      const phase = def.phases[i];
      if (phase === null || typeof phase !== "object" || typeof phase.run !== "function") {
        throw new TypeError("step.workflow phase " + i + " must be an object with a run(step, prevResults) function");
      }
      prevResults = await phase.run(step, prevResults);
    }
    return prevResults;
  };

  const step = { workflow, parallel, agent };
  Object.freeze(step);
  return step;
}`;

const installStep = vm.runInContext(INSTALL_STEP, context, { filename: "step_installer.js" });
const step = installStep(hostCall);

function describeError(err) {
  if (err && typeof err === "object") {
    const name = err.name || "Error";
    const message = err.message || String(err);
    return name + ": " + message;
  }
  return String(err);
}

function compile(scriptSource) {
  const wrapped = '"use strict";\n(async (step) => {\n' + scriptSource + "\n})";
  const compiled = new vm.Script(wrapped, { filename: "workflow_script.js" });
  return compiled.runInContext(context, { timeout: 2000 });
}

async function finish(payload) {
  await writeLine(payload);
  process.exit(0);
}

async function run(scriptSource) {
  if (typeof scriptSource !== "string" || !scriptSource.trim()) {
    await finish({ type: "done", ok: false, started: false, stage: "compile", error: "workflow script is empty" });
    return;
  }
  if (scriptSource.length > 500000) {
    await finish({ type: "done", ok: false, started: false, stage: "compile", error: "workflow script is too large (over 500000 characters)" });
    return;
  }
  let fn;
  try {
    fn = compile(scriptSource);
  } catch (err) {
    await finish({ type: "done", ok: false, started: false, stage: "compile", error: describeError(err) });
    return;
  }
  if (typeof fn !== "function") {
    await finish({ type: "done", ok: false, started: false, stage: "compile", error: "workflow script did not evaluate to an async function" });
    return;
  }
  await writeLine({ type: "started" });
  let result;
  try {
    result = await fn(step);
  } catch (err) {
    await finish({ type: "done", ok: false, started: true, error: describeError(err) });
    return;
  }
  let serialized;
  try {
    serialized = result === undefined ? null : JSON.parse(JSON.stringify(result));
  } catch (err) {
    await finish({ type: "done", ok: false, started: true, error: "workflow result is not JSON-serializable: " + describeError(err) });
    return;
  }
  await finish({ type: "done", ok: true, started: true, result: serialized });
}

let initialized = false;
const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  if (!line.trim()) return;
  let msg;
  try {
    msg = JSON.parse(line);
  } catch (_err) {
    return;
  }
  if (msg && msg.type === "response") {
    const waiter = pending.get(msg.id);
    if (!waiter) return;
    pending.delete(msg.id);
    if (msg.error) {
      waiter.resolve(JSON.stringify({ ok: false, reason: String(msg.error) }));
    } else {
      waiter.resolve(JSON.stringify(msg.result));
    }
  } else if (msg && msg.type === "init" && !initialized) {
    initialized = true;
    run(msg.script).catch((err) =>
      finish({ type: "done", ok: false, started: false, error: describeError(err) })
    );
  }
});
rl.on("close", () => {
  // stdin closed by the engine: nothing more will arrive. Keep pending calls unresolved
  // and let the Python side terminate the process.
});
