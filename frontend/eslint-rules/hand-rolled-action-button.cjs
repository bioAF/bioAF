/**
 * A raw <button> painted as the primary or the danger action: a `bg-bioaf-600`, `bg-bioaf-700` or
 * `bg-red-600` fill (any variant prefix, such as `hover:`) with `text-white`, anywhere in the class text of
 * its opening tag. Class text is every string literal and template-literal chunk in the tag's attributes,
 * so a plain string, a template literal, a conditional and a cn()/clsx-style call are all seen, and
 * comments are not.
 *
 * New primary and danger actions use `components/ui/Button`. The ones left from the sweep are recorded per
 * file in `allowance` (path relative to `root`). Each file is held to exactly its count: more is reported
 * on the extra buttons, fewer is reported as a stale allowance that must be lowered, so a converted
 * button's allowance cannot later be spent on a new one.
 */
const path = require("path");

const FILL = /\b(bg-bioaf-(600|700)|bg-red-600)\b/;
const TEXT_WHITE = /\btext-white\b/;

function classText(node, visitorKeys, out) {
  if (!node || typeof node.type !== "string") return out;
  if (node.type === "Literal" && typeof node.value === "string") out.push(node.value);
  if (node.type === "TemplateElement") out.push(node.value.cooked ?? node.value.raw);
  for (const key of visitorKeys[node.type] || []) {
    const child = node[key];
    if (Array.isArray(child)) child.forEach((c) => classText(c, visitorKeys, out));
    else classText(child, visitorKeys, out);
  }
  return out;
}

/** @type {import("eslint").Rule.RuleModule} */
module.exports = {
  meta: {
    type: "suggestion",
    docs: { description: "Primary and danger actions use components/ui/Button, not a hand-rolled <button>." },
    schema: [
      {
        type: "object",
        properties: {
          root: { type: "string" },
          allowance: { type: "object", additionalProperties: { type: "integer", minimum: 1 } },
        },
        required: ["root", "allowance"],
        additionalProperties: false,
      },
    ],
    messages: {
      overAllowance:
        "Hand-rolled primary/danger <button> ({{count}} in this file, {{allowed}} allowed). Use Button from @/components/ui/Button.",
      staleAllowance:
        "{{file}} is allowed {{allowed}} hand-rolled primary/danger <button> but has {{count}}. Lower its entry in eslint-rules/hand-rolled-action-button.allowlist.json to {{count}} (remove it at 0).",
    },
  },
  create(context) {
    const { root, allowance } = context.options[0];
    const file = path.relative(root, context.filename).split(path.sep).join("/");
    const allowed = Object.prototype.hasOwnProperty.call(allowance, file) ? allowance[file] : 0;
    const visitorKeys = context.sourceCode.visitorKeys;
    const found = [];

    return {
      JSXOpeningElement(node) {
        if (node.name.type !== "JSXIdentifier" || node.name.name !== "button") return;
        const strings = [];
        for (const attribute of node.attributes) classText(attribute, visitorKeys, strings);
        const text = strings.join(" ");
        if (FILL.test(text) && TEXT_WHITE.test(text)) found.push(node);
      },
      "Program:exit"(program) {
        const count = found.length;
        const data = { file, count: String(count), allowed: String(allowed) };
        if (count > allowed) {
          for (const node of found.slice(allowed)) context.report({ node, messageId: "overAllowance", data });
        } else if (count < allowed) {
          context.report({ node: program, loc: { line: 1, column: 0 }, messageId: "staleAllowance", data });
        }
      },
    };
  },
};
