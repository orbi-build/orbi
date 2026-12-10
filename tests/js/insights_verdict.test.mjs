/**
 * Issue #2603: the shipped `insights_verdict` Pi tool.
 *
 * The insights command asks the review model why later changes reworked an
 * Orbi delivery. The answer is a schema-checked tool call: Pi validates the
 * arguments with this TypeBox schema BEFORE `execute` runs, and `execute`
 * writes exactly those validated arguments to the path the engine names.
 *
 * Run with `node --test tests/js/*.test.mjs` (CI step "Run the Node
 * extension test"); `typebox` is pinned to the version Pi resolves.
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { Value } from "typebox/value";

import insightsVerdict, {
  INSIGHTS_TOOL_NAME,
  INSIGHTS_VERDICT_ENV,
  insightsVerdictTool,
} from "../../src/orbi/extensions/insights_verdict.ts";

const EVOLUTION = {
  verdicts: [
    { change: "1862", category: "evolution", reason: "Pure refactor." },
  ],
};

const SPEC_GAP = {
  verdicts: [
    {
      change: "1688",
      category: "spec_gap",
      reason: "One invalid surplus entry failed the whole run.",
      root_cause: "ticket_wrong",
      ticket_quote: "After the existing validation, keep the first N entries.",
      rule_suggestion: "State the order of truncation and validation.",
    },
  ],
};

function validates(args) {
  return Value.Check(insightsVerdictTool.parameters, args);
}

function verdictFile() {
  const directory = mkdtempSync(join(tmpdir(), "orbi-insights-js-"));
  return join(directory, "verdict.json");
}

test("the schema accepts the answer shape the prompt asks for", () => {
  assert.equal(validates(EVOLUTION), true);
  assert.equal(validates(SPEC_GAP), true);
});

test("the schema rejects an unknown category or a missing change", () => {
  assert.equal(
    validates({ verdicts: [
      { change: "1", category: "consolidation", reason: "x" },
    ] }),
    false,
  );
  // Issue #2655: a requirement that changed after the delivery is
  // `evolution`; the removed name is rejected like any unknown category.
  assert.equal(
    validates({ verdicts: [
      { change: "1", category: "requirement_change", reason: "x" },
    ] }),
    false,
  );
  assert.equal(
    validates({ verdicts: [{ category: "evolution", reason: "x" }] }),
    false,
  );
  assert.equal(validates({ verdicts: [] }), false);
  assert.equal(validates({}), false);
});

test("the schema requires the ticket fields for spec_gap/delivery_defect", () => {
  assert.equal(
    validates({ verdicts: [
      { change: "1", category: "spec_gap", reason: "x" },
    ] }),
    false,
  );
  assert.equal(
    validates({ verdicts: [
      { change: "1", category: "delivery_defect", reason: "x", root_cause: "r" },
    ] }),
    false,
  );
});

test("the schema rejects unknown fields and a non-string root cause", () => {
  assert.equal(
    validates({ verdicts: [
      { change: "1", category: "evolution", reason: "x", kind: "split" },
    ] }),
    false,
  );
  assert.equal(
    validates({ verdicts: [
      {
        change: "1", category: "spec_gap", reason: "x",
        root_cause: 7, ticket_quote: "q", rule_suggestion: "r",
      },
    ] }),
    false,
  );
});

test("execute writes the validated arguments and terminates the run", async () => {
  const out = verdictFile();
  process.env[INSIGHTS_VERDICT_ENV] = out;
  try {
    const result = await insightsVerdictTool.execute("call-1", SPEC_GAP);
    assert.equal(result.terminate, true);
    assert.deepEqual(JSON.parse(readFileSync(out, "utf8")), SPEC_GAP);
  } finally {
    delete process.env[INSIGHTS_VERDICT_ENV];
  }
});

test("execute fails fast when the engine passed no output path", async () => {
  delete process.env[INSIGHTS_VERDICT_ENV];
  await assert.rejects(
    () => insightsVerdictTool.execute("call-1", EVOLUTION),
    new RegExp(INSIGHTS_VERDICT_ENV),
  );
});

test("the extension registers exactly this one tool", () => {
  const registered = [];
  insightsVerdict({ registerTool: (tool) => registered.push(tool) });
  assert.deepEqual(registered, [insightsVerdictTool]);
  assert.equal(insightsVerdictTool.name, INSIGHTS_TOOL_NAME);
});
