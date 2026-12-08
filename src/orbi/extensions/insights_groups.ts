/**
 * Issue #2608: the delivery-insights grouping answer.
 *
 * `orbi insights` hands every `spec_gap` and `delivery_defect` verdict of the
 * last 4 weeks (plus the proposals it already filed) to ONE review-role
 * session and asks which verdicts share one cause. The answer is a
 * schema-checked tool call, the same pattern as the judgment's
 * `insights_verdict` (`insights_verdict.ts`), so an unknown category, an
 * empty group or a malformed `why` never reaches the engine's file.
 *
 * Pi validates the model's arguments against `parameters` BEFORE
 * `execute` runs, and `execute` writes the validated arguments to the
 * path the engine names in `ORBI_INSIGHTS_GROUPS_OUT`, returning
 * `terminate: true` to end the run on the tool call.
 *
 * Pi aliases `typebox` to its own pinned copy when it loads an extension,
 * so this file needs no package.json of its own.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { writeFileSync } from "node:fs";

/** The environment variable naming the file the answer is written to. */
export const INSIGHTS_GROUPS_ENV = "ORBI_INSIGHTS_GROUPS_OUT";

/** The tool name the grouping prompt tells the model to call. */
export const INSIGHTS_GROUPS_TOOL_NAME = "insights_groups";

const group = Type.Object(
	{
		cause: Type.String({
			description:
				"A short kebab-case name of the shared cause, e.g. base-absorb-without-ci",
		}),
		category: Type.Union([
			Type.Literal("spec_gap"),
			Type.Literal("delivery_defect"),
		]),
		verdicts: Type.Array(
			Type.String({
				description:
					"A verdict id exactly as it appears in the evidence",
			}),
			{
				minItems: 1,
				description:
					"The verdicts of this cause, each id used in exactly one group",
			},
		),
		why: Type.String({
			description:
				"One sentence naming the shared cause, the reason a person reads",
		}),
		covered_by: Type.Optional(
			Type.Integer({
				description:
					"The number of an existing proposal that already covers this cause; omit it when none does",
			}),
		),
	},
	{ additionalProperties: false },
);

const parameters = Type.Object(
	{
		groups: Type.Array(group, {
			description:
				"One group per shared cause; an empty list when no two verdicts share a cause",
		}),
	},
	{ additionalProperties: false },
);

/** The one tool the grouping session exposes. */
export const insightsGroupsTool = {
	name: INSIGHTS_GROUPS_TOOL_NAME,
	label: "Insights groups",
	description:
		"Return the verdicts grouped by shared cause. Call this exactly once; " +
		"it is the only way to answer.",
	parameters,
	async execute(_toolCallId: string, args: object) {
		const out = process.env[INSIGHTS_GROUPS_ENV];
		if (!out) {
			throw new Error(`${INSIGHTS_GROUPS_ENV} is not set`);
		}
		writeFileSync(out, JSON.stringify(args), "utf8");
		return {
			content: [{ type: "text" as const, text: "Groups recorded." }],
			details: undefined,
			terminate: true,
		};
	},
};

export default function insightsGroups(pi: ExtensionAPI) {
	pi.registerTool(insightsGroupsTool);
}
