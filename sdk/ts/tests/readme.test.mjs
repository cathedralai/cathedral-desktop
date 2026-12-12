// Runs the JavaScript examples in README.md against the local mock server, so the documented
// calls stay correct. No API key is needed and no real desktop is started.
//
// - A block that calls Desktop.create runs as written.
// - Any other block is a fragment: it runs with a ready `desktop` variable.
// - The Claude loop runs with a scripted stand-in for the "@anthropic-ai/sdk" package.

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import * as sdk from "../src/index.mjs";
import { startMockServer } from "./mock_server.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const readme = await readFile(path.join(here, "..", "README.md"), "utf8");
const blocks = [...readme.matchAll(/^```js\n([\s\S]*?)^```/gm)].map((match) => match[1]);

const SCRIPTED_CLAUDE = `
const scripted = { requests: [] };
class Anthropic {
  messages = {
    create: async (request) => {
      scripted.requests.push({ ...request, messages: [...request.messages] });
      const turn = scripted.requests.length;
      if (turn === 1) {
        return { content: [{ type: "tool_use", id: "toolu_1", name: "screenshot", toolset_name: "computer", input: {} }] };
      }
      if (turn === 2) {
        return {
          content: [
            { type: "thinking", thinking: "", signature: "sig" },
            { type: "tool_use", id: "toolu_2", name: "left_click", toolset_name: "computer", input: { coordinate: [320, 200] } },
            { type: "tool_use", id: "toolu_3", name: "type", toolset_name: "computer", input: { text: "hi" } },
          ],
        };
      }
      return { content: [{ type: "text", text: "The title is Example Domain." }] };
    },
  };
}
process.on("exit", () => process.stderr.write("SCRIPTED " + JSON.stringify(scripted.requests) + "\\n"));
`;

function title(block) {
  const first = block.split("\n").find((line) => line.trim()) ?? "";
  return first.trim().slice(0, 60);
}

function buildModule(block) {
  let code = block;
  let prelude = "";
  let postlude = "";
  if (code.includes('from "@anthropic-ai/sdk"')) {
    code = code.replace(/^import Anthropic from "@anthropic-ai\/sdk";\n/m, "");
    prelude += SCRIPTED_CLAUDE;
  }
  if (!code.includes('from "@cathedral/computer"')) {
    prelude += 'import { Desktop } from "@cathedral/computer";\n';
  }
  if (!code.includes("Desktop.create(")) {
    prelude += "const desktop = await Desktop.create({ maxSpendUsd: 0.25 });\ntry {\n";
    postlude += "\n} finally {\n  await desktop.delete();\n}\n";
  }
  // Imports must stay at the top of the module, before the prelude's own statements.
  const imports = [];
  code = code.replace(/^import .*;\n/gm, (line) => {
    imports.push(line);
    return "";
  });
  return imports.join("") + prelude + code + postlude;
}

function run(file, cwd, env) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [file], { cwd, env });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => (stdout += chunk));
    child.stderr.on("data", (chunk) => (stderr += chunk));
    child.on("close", (code) => resolve({ code, stdout, stderr }));
  });
}

test("README has JavaScript examples", () => {
  assert.ok(blocks.length >= 8, `found ${blocks.length} blocks`);
});

test("README imports only names that the package exports", () => {
  for (const block of blocks) {
    for (const match of block.matchAll(/import \{([^}]+)\} from "@cathedral\/computer";/g)) {
      for (const name of match[1].split(",").map((part) => part.trim()).filter(Boolean)) {
        assert.ok(name in sdk, `README imports ${name}, which the package does not export`);
      }
    }
  }
});

for (const [index, block] of blocks.entries()) {
  test(`README example ${index + 1} runs: ${title(block)}`, async () => {
    const mock = await startMockServer();
    // The temp folder is inside the package, so "@cathedral/computer" resolves to this package.
    const dir = await mkdtemp(path.join(here, ".readme-"));
    try {
      const file = path.join(dir, "example.mjs");
      await writeFile(file, buildModule(block));
      const env = {
        PATH: process.env.PATH ?? "",
        HOME: dir,
        CATHEDRAL_API_KEY: "readme-test-key",
        CATHEDRAL_API_BASE: mock.baseUrl,
      };
      const result = await run(file, dir, env);
      const errors = result.stderr.split("\n").filter((line) => line && !line.startsWith("SCRIPTED ")).join("\n");
      assert.equal(result.code, 0, errors || result.stdout);

      const scriptedLine = result.stderr.split("\n").find((line) => line.startsWith("SCRIPTED "));
      if (scriptedLine) checkClaudeLoop(JSON.parse(scriptedLine.slice("SCRIPTED ".length)), result.stdout);
    } finally {
      await rm(dir, { recursive: true, force: true });
      await mock.close();
    }
  });
}

function checkClaudeLoop(requests, printed) {
  assert.equal(requests.length, 3);
  const first = requests[0];
  assert.equal(first.model, "claude-opus-5-5");
  assert.equal("betas" in first, false);
  assert.deepEqual(first.tools, [{ type: "computer_toolset_20260801", configs: { zoom: { enabled: false } } }]);

  // Each tool call of a reply gets exactly one result, in order, and each result names the toolset.
  const secondTurnResults = requests[1].messages.at(-1).content;
  assert.deepEqual(secondTurnResults.map((result) => result.tool_use_id), ["toolu_1"]);
  const thirdTurnResults = requests[2].messages.at(-1).content;
  assert.deepEqual(thirdTurnResults.map((result) => result.tool_use_id), ["toolu_2", "toolu_3"]);
  for (const result of [...secondTurnResults, ...thirdTurnResults]) {
    assert.equal(result.type, "tool_result");
    assert.equal(result.toolset_name, "computer");
    assert.ok(!result.is_error, JSON.stringify(result).slice(0, 300));
  }
  assert.ok(secondTurnResults[0].content.some((part) => part.type === "image"));

  // The reply blocks go back unchanged, including blocks that are not tool calls.
  const assistantTurn = requests[2].messages.at(-2);
  assert.equal(assistantTurn.role, "assistant");
  assert.deepEqual(assistantTurn.content.map((block) => block.type), ["thinking", "tool_use", "tool_use"]);

  assert.match(printed, /The title is Example Domain\./);
}
