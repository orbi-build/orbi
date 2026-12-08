/**
 * Issue #2603: the delivery-insights judgment's structured answer.
 *
 * The insights command asks a model why later changes reworked an Orbi
 * delivery. The answer used to be a design decision in free text; this
 * extension makes it a schema-checked tool call, the same pattern as the
 * clarification gate's `clarify_verdict`.
 *
 * Pi validates the model's arguments against `parameters` BEFORE
 * `execute` runs (validateToolArguments -> Compile(parameters).Check), so
 * an unknown category, a missing change, a malformed text field or a
 * non-canonical root cause never reaches the engine's file. `execute`
 * writes the validated arguments to the path the engine names in
 * `ORBI_INSIGHTS_OUT` and returns `terminate: true`, ending the run on
 * the tool call.
 *
 * Pi aliases `typebox` to its own pinned copy when it loads an extension,
 * so this file needs no package.json of its own.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { writeFileSync } from "node:fs";

/** The environment variable naming the file the answer is written to. */
export const INSIGHTS_VERDICT_ENV = "ORBI_INSIGHTS_OUT";

/** The tool name the insights prompt tells the model to call. */
export const INSIGHTS_TOOL_NAME = "insights_verdict";

/** The five categories one later change can carry. */
export const INSIGHTS_CATEGORIES = [
	"spec_gap",
	"delivery_defect",
	"requirement_change",
	"evolution",
	"unclear",
] as const;

const ticketVerdict = Type.Object(
	{
		change: Type.String({
			description:
				"The change id exactly as it appears in the evidence (a PR number or a short commit SHA)",
		}),
		category: Type.Union([
			Type.Literal(INSIGHTS_CATEGORIES[0]),
			Type.Literal(INSIGHTS_CATEGORIES[1]),
		]),
		reason: Type.String({
			description: "One sentence explaining the category",
		}),
		root_cause: Type.String({
			description:
				"The kind of ticket defect, e.g. ticket_wrong or edge_case",
		}),
		ticket_quote: Type.String({
			description:
				"A verbatim sentence from the delivery's Issue (never translate it)",
		}),
		rule_suggestion: Type.String({
			description: "One rule a future ticket should add",
		}),
	},
	{ additionalProperties: false },
);

const otherVerdict = Type.Object(
	{
		change: Type.String({
			description:
				"The change id exactly as it appears in the evidence (a PR number or a short commit SHA)",
		}),
		category: Type.Union([
			Type.Literal(INSIGHTS_CATEGORIES[2]),
			Type.Literal(INSIGHTS_CATEGORIES[3]),
			Type.Literal(INSIGHTS_CATEGORIES[4]),
		]),
		reason: Type.String({
			description: "One sentence explaining the category",
		}),
	},
	{ additionalProperties: false },
);

const verdict = Type.Union([ticketVerdict, otherVerdict]);

const parameters = Type.Object(
	{
		verdicts: Type.Array(verdict, {
			minItems: 1,
			description:
				"Exactly one verdict per later change in the evidence, in the same order",
		}),
	},
	{ additionalProperties: false },
);

/** The one tool the insights session exposes. */
export const insightsVerdictTool = {
	name: INSIGHTS_TOOL_NAME,
	label: "Insights verdict",
	description:
		"Return one rework judgment per later change. Call this exactly once; " +
		"it is the only way to answer.",
	parameters,
	async execute(_toolCallId: string, args: object) {
		const out = process.env[INSIGHTS_VERDICT_ENV];
		if (!out) {
			throw new Error(`${INSIGHTS_VERDICT_ENV} is not set`);
		}
		writeFileSync(out, JSON.stringify(args), "utf8");
		return {
			content: [
				{ type: "text" as const, text: "Verdicts recorded." },
			],
			details: undefined,
			terminate: true,
		};
	},
};

export default function insightsVerdict(pi: ExtensionAPI) {
	pi.registerTool(insightsVerdictTool);
}
